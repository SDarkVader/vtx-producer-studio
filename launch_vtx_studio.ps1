<#
.SYNOPSIS
    Launch VTX Producer Studio (Pure Native Windows Desktop App, zero WebGL).
#>
$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoRoot

# Pure Native Raster Qt6 -- Zero WebGL / OpenGL
$env:QT_OPENGL = "software"
$env:QT_QUICK_BACKEND = "software"

$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$VenvPythonW = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"

function Resolve-Uv {
    $localUv = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
    if (Test-Path $localUv) { return $localUv }
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

if (-not (Test-Path $VenvPython)) {
    $uvExe = Resolve-Uv
    if (-not $uvExe) {
        Write-Error "Neither .venv nor uv was found. Install uv or run 'uv sync --python 3.12'."
        exit 1
    }
    Write-Host "Syncing VTX Producer Studio Python 3.12 environment..." -ForegroundColor Cyan
    & $uvExe sync --python 3.12
    if ($LASTEXITCODE -ne 0) {
        Write-Error "uv sync failed with exit code $LASTEXITCODE"
        exit $LASTEXITCODE
    }
}

$useConsole = $false
$forwardArgs = New-Object System.Collections.Generic.List[string]
foreach ($arg in $args) {
    if ($arg -ieq "-Console" -or $arg -ieq "--console") {
        $useConsole = $true
        continue
    }
    if ($arg -ieq "--smoke-screenshot" -or $arg -ieq "--help" -or $arg -ieq "-h") {
        $useConsole = $true
    }
    $forwardArgs.Add([string]$arg)
}

$pyArgs = @("-m", "vtx_studio") + $forwardArgs.ToArray()

if ($useConsole -or -not (Test-Path $VenvPythonW)) {
    & $VenvPython @pyArgs
    exit $LASTEXITCODE
} else {
    Start-Process -FilePath $VenvPythonW -ArgumentList $pyArgs -WorkingDirectory $RepoRoot
}
