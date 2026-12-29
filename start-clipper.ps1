<#
.SYNOPSIS
    Starts CutVera locally in the foreground bound strictly to 127.0.0.1.
.DESCRIPTION
    Resolves its own location safely, uses the isolated .venv Python 3.12 runtime,
    validates config.toml, runs startup doctor checks, prevents duplicate instances,
    opens the browser only after /api/health is ready, and exits cleanly on Ctrl+C.
#>
[CmdletBinding()]
param(
    [switch]$NoBrowser,
    [string]$ConfigPath = ""
)

$ErrorActionPreference = "Stop"
$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvPy = Join-Path $AppDir ".venv\Scripts\python.exe"
$ResolvedConfig = if ($ConfigPath) { $ConfigPath } else { Join-Path $AppDir "config.toml" }

if (-not (Test-Path -LiteralPath $VenvPy)) {
    Write-Error "Virtual environment not found at '$VenvPy'. Run: python -m venv .venv"
    exit 1
}

if (-not (Test-Path -LiteralPath $ResolvedConfig)) {
    Write-Error "Configuration file not found at '$ResolvedConfig'. Copy config.example.toml to config.toml."
    exit 2
}

Push-Location -LiteralPath $AppDir
try {
    $LauncherArgs = @("-m", "app.launcher", "--config", $ResolvedConfig)
    if ($NoBrowser) {
        $LauncherArgs += "--no-browser"
    }
    & $VenvPy @LauncherArgs
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
