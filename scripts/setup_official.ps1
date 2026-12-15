# Official Blender Lab MCP baseline: clone @dbbf836, .venv-official with the same mcp SDK as Plumb,
# extension build + install into an isolated BLENDER_USER_RESOURCES (never touches %APPDATA%).
# Usage: powershell -ExecutionPolicy Bypass -File scripts\setup_official.ps1
param(
    [string]$Commit = "dbbf836ad4b1025f14a2b3b504c43903f39e0b04",
    [string]$Repo = "https://projects.blender.org/lab/blender_mcp",
    [string]$McpVersion = "1.30.0",
    [string]$Python = "C:\Python311\python.exe",
    [string]$Blender = $env:PLUMB_BLENDER
)
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$Root = Split-Path -Parent $PSScriptRoot
if (-not $Blender) { $Blender = Join-Path $env:LOCALAPPDATA "plumb\blender\blender-5.2.5-windows-x64\blender.exe" }
if (-not (Test-Path $Blender)) { throw "blender.exe not found: $Blender (run scripts\setup.ps1 first)" }

function Invoke-Checked([string]$Exe, [string[]]$ArgList) {
    & $Exe @ArgList
    if ($LASTEXITCODE -ne 0) { throw "$Exe $($ArgList -join ' ') failed with exit code $LASTEXITCODE" }
}

# --- clone, pinned -------------------------------------------------------
$tp = Join-Path $Root "third_party"
$src = Join-Path $tp "blender_mcp"
if (-not (Test-Path (Join-Path $src ".git"))) {
    New-Item -ItemType Directory -Force $src | Out-Null
    Invoke-Checked "git" @("-C", $src, "init", "--quiet")
    Invoke-Checked "git" @("-C", $src, "remote", "add", "origin", $Repo)
}
Invoke-Checked "git" @("-C", $src, "fetch", "--quiet", "--depth", "1", "origin", $Commit)
Invoke-Checked "git" @("-C", $src, "checkout", "--quiet", "--force", "FETCH_HEAD")
$head = (& git -C $src rev-parse HEAD).Trim()
if ($head -ne $Commit) { throw "third_party/blender_mcp is at $head, expected $Commit" }
Write-Host "upstream pinned at $head"

# --- .venv-official ------------------------------------------------------
$venvPy = Join-Path $Root ".venv-official\Scripts\python.exe"
if (-not (Test-Path $venvPy)) { Invoke-Checked $Python @("-m", "venv", (Join-Path $Root ".venv-official")) }
Invoke-Checked $venvPy @("-m", "pip", "install", "--quiet", "--upgrade", "pip")
# Pin the SDK first so the official package resolves to the same mcp as Plumb.
Invoke-Checked $venvPy @("-m", "pip", "install", "--quiet", "mcp[cli]==$McpVersion", (Join-Path $src "mcp"))
$sdk = (& $venvPy -c "import importlib.metadata as m; print(m.version('mcp'))").Trim()
if ($sdk -ne $McpVersion) { throw ".venv-official has mcp $sdk, expected $McpVersion" }
# No BOM, and the local blender-mcp file:// URL (absolute path, includes the user name) becomes repo-relative.
$freeze = (& $venvPy -m pip freeze) -replace '^blender-mcp @ file:///.*$', './third_party/blender_mcp/mcp'
[IO.File]::WriteAllLines((Join-Path $Root "requirements-official.lock"), [string[]]$freeze)

# --- isolated extension build + install ----------------------------------
$iso = Join-Path $tp "blender_user"          # BLENDER_USER_RESOURCES for every official process
$build = Join-Path $tp "build"
New-Item -ItemType Directory -Force $iso, $build | Out-Null
Get-ChildItem $build -Filter "mcp-*.zip" -ErrorAction SilentlyContinue | Remove-Item -Force
$env:BLENDER_USER_RESOURCES = $iso
Invoke-Checked $Blender @("--factory-startup", "--command", "extension", "build",
    "--source-dir=$(Join-Path $src 'addon\blender_mcp_addon')", "--output-dir=$build")
$zip = Get-ChildItem $build -Filter "mcp-*.zip" | Select-Object -First 1
if (-not $zip) { throw "extension build produced no mcp-*.zip in $build" }
Invoke-Checked $Blender @("--online-mode", "--background", "--factory-startup", "--command", "extension",
    "install-file", $zip.FullName, "--repo", "user_default", "--enable")
$installed = Get-ChildItem -Recurse -Directory $iso -Filter "mcp" | Where-Object { $_.FullName -match "extensions\\user_default\\mcp$" }
if (-not $installed) { throw "extension not found under $iso\...\extensions\user_default\mcp" }
Write-Host "official extension installed: $($installed.FullName)"
Write-Host "setup_official ok. BLENDER_USER_RESOURCES=$iso"
