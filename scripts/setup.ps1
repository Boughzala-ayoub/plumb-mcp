# Plumb Phase 0 setup: pinned Blender (SHA-256 checked), .venv, requirements.lock, doctor.
# Usage: powershell -ExecutionPolicy Bypass -File scripts\setup.ps1 [-SkipDoctor]
param(
    [string]$BlenderVersion = "5.2.5",
    [string]$Python = "",
    [switch]$SkipDoctor
)
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$Root = Split-Path -Parent $PSScriptRoot

function Resolve-Python311([string]$Requested) {
    if ($Requested) {
        if (-not (Test-Path $Requested)) { throw "Python not found at: $Requested" }
        return $Requested
    }
    $candidates = @(
        "C:\Python311\python.exe",
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\python.exe")
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { return $c }
    }
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $found = & py -3.11 -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $found -and (Test-Path $found.Trim())) { return $found.Trim() }
    }
    if (Get-Command python -ErrorAction SilentlyContinue) {
        $ver = & python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
        if ($LASTEXITCODE -eq 0 -and $ver.Trim() -eq "3.11") {
            return (& python -c "import sys; print(sys.executable)").Trim()
        }
    }
    throw "Python 3.11 is required. Install it with: winget install Python.Python.3.11  (or pass -Python C:\path\to\python.exe)"
}
$Python = Resolve-Python311 $Python
Write-Host "Using Python 3.11: $Python"

function Invoke-Checked([string]$Exe, [string[]]$ArgList) {
    & $Exe @ArgList
    if ($LASTEXITCODE -ne 0) { throw "$Exe $($ArgList -join ' ') failed with exit code $LASTEXITCODE" }
}

# --- Blender -------------------------------------------------------------
$series = ($BlenderVersion -split '\.')[0..1] -join '.'
$name = "blender-$BlenderVersion-windows-x64"
$base = "https://download.blender.org/release/Blender$series"
$plumbHome = Join-Path $env:LOCALAPPDATA "plumb"
$dlDir = Join-Path $plumbHome "downloads"
$blDir = Join-Path $plumbHome "blender"
$zip = Join-Path $dlDir "$name.zip"
$exe = Join-Path $blDir "$name\blender.exe"
New-Item -ItemType Directory -Force $dlDir, $blDir | Out-Null

$shaLine = (Invoke-WebRequest -UseBasicParsing "$base/blender-$BlenderVersion.sha256").Content -split "`n" |
    Where-Object { $_ -match "\s$name\.zip\s*$" }
if (-not $shaLine) { throw "no SHA-256 line for $name.zip in blender-$BlenderVersion.sha256" }
$expected = ($shaLine -split '\s+')[0].ToLower()

if (-not (Test-Path $zip) -or (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower() -ne $expected) {
    Write-Host "Downloading $name.zip ..."
    Invoke-Checked "curl.exe" @("-L", "--fail", "--silent", "--show-error", "-o", $zip, "$base/$name.zip")
}
$actual = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()
if ($actual -ne $expected) { throw "SHA-256 mismatch for $zip`n expected $expected`n actual   $actual" }
Write-Host "SHA-256 ok: $actual"

if (-not (Test-Path $exe)) {
    Write-Host "Extracting to $blDir ..."
    # Windows' own bsdtar reads zip, much faster than Expand-Archive. Git's GNU tar, if first on PATH, can't.
    Invoke-Checked (Join-Path $env:SystemRoot "System32\tar.exe") @("-xf", $zip, "-C", $blDir)
}
if (-not (Test-Path $exe)) { throw "blender.exe missing after extract: $exe" }
@{ version = $BlenderVersion; zip = "$name.zip"; sha256 = $actual; exe = $exe } |
    ConvertTo-Json | ForEach-Object { [IO.File]::WriteAllText((Join-Path $blDir "$name.json"), $_) }

# --- .venv ---------------------------------------------------------------
$venvPy = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) { Invoke-Checked $Python @("-m", "venv", (Join-Path $Root ".venv")) }
Invoke-Checked $venvPy @("-m", "pip", "install", "--quiet", "--upgrade", "pip")
Invoke-Checked $venvPy @("-m", "pip", "install", "--quiet", "-e", "$Root[bench,dev]")
$lock = & $venvPy -m pip freeze --exclude-editable
if ($LASTEXITCODE -ne 0) { throw "pip freeze failed" }
[IO.File]::WriteAllLines((Join-Path $Root "requirements.lock"), [string[]]$lock)   # no BOM
Write-Host "requirements.lock: $($lock.Count) packages"

if (-not $SkipDoctor) {
    $env:PLUMB_BLENDER = $exe
    Invoke-Checked $venvPy @((Join-Path $Root "scripts\doctor.py"))
}
Write-Host "setup ok. PLUMB_BLENDER=$exe"
