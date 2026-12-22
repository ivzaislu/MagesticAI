# =============================================================================
# OpenMagic AI - Windows uninstaller (symmetric to install-windows.ps1)
#
# Stops and removes autostart (scheduled task "OpenMagicWeb" and/or the
# startup-folder shortcut), removes the generated launcher .cmd and kills a
# still-running server started from apps/web-server/.venv.
#
# By default it does NOT touch: the venv, the frontend build (static/),
# apps/web-server/.env and the API token / data dir (~/.openmagic-ai).
# Use the flags below for optional cleanup.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\uninstall-windows.ps1
#       [-RemoveVenv] [-RemoveStatic] [-RemoveEnv] [-RemoveData]
#
# Exit codes: 0 success, 1 cleanup failure
# =============================================================================

[CmdletBinding()]
param(
    [switch]$RemoveVenv,     # delete apps/web-server/.venv
    [switch]$RemoveStatic,   # delete apps/web-server/static (frontend build)
    [switch]$RemoveEnv,      # delete apps/web-server/.env
    [switch]$RemoveData      # delete ~/.openmagic-ai (token, logs, web UI data!)
)

$ErrorActionPreference = 'Stop'

$RepoRoot     = Split-Path -Parent $PSScriptRoot
$WebServerDir = Join-Path $RepoRoot 'apps\web-server'
$VenvDir      = Join-Path $WebServerDir '.venv'
$StaticDir    = Join-Path $WebServerDir 'static'
$EnvFile      = Join-Path $WebServerDir '.env'
$DataDir      = Join-Path $env:USERPROFILE '.openmagic-ai'
$LauncherCmd  = Join-Path $DataDir 'run-web-server.cmd'
$StartupDir   = [Environment]::GetFolderPath('Startup')
$StartupLink  = Join-Path $StartupDir 'OpenMagicWeb.lnk'
$TaskName     = 'OpenMagicWeb'

function Write-Step([string]$msg) { Write-Host ""; Write-Host "==> $msg" -ForegroundColor Cyan }
function Write-Ok([string]$msg)   { Write-Host "    [OK] $msg" -ForegroundColor Green }
function Write-Info([string]$msg) { Write-Host "    $msg" }
function Write-Warn([string]$msg) { Write-Host "    [WARN] $msg" -ForegroundColor Yellow }

Write-Host "=============================================================="
Write-Host " OpenMagic AI - Windows uninstaller"
Write-Host "=============================================================="

# --- 1. Stop and remove autostart -------------------------------------------
Write-Step "Removing autostart"

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    try {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Ok "Scheduled task '$TaskName' stopped and unregistered"
    } catch {
        Write-Warn "Failed to remove scheduled task: $($_.Exception.Message)"
    }
} else {
    Write-Info "Scheduled task '$TaskName' not found - nothing to do"
}

if (Test-Path $StartupLink) {
    try {
        Remove-Item $StartupLink -Force
        Write-Ok "Startup shortcut removed: $StartupLink"
    } catch {
        Write-Warn "Failed to remove startup shortcut: $($_.Exception.Message)"
    }
} else {
    Write-Info "Startup shortcut not found - nothing to do"
}

# --- 2. Kill leftover server process (only ours: venv python on the launcher) -
Write-Step "Checking for a running server process"

$venvPython = Join-Path $VenvDir 'Scripts\python.exe'
$killed = $false
Get-NetTCPConnection -LocalPort 3101 -State Listen -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -Unique |
    ForEach-Object {
        $proc = Get-Process -Id $_ -ErrorAction SilentlyContinue
        if ($proc -and $proc.Path -and $proc.Path.StartsWith($VenvDir, [StringComparison]::OrdinalIgnoreCase)) {
            Write-Info "Stopping server process PID $_ ($($proc.Path))"
            Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue
            $killed = $true
        }
    }
if (-not $killed) { Write-Ok "No server process from $VenvDir is running" }

# --- 3. Launcher wrapper -----------------------------------------------------
Write-Step "Removing launcher"
if (Test-Path $LauncherCmd) {
    Remove-Item $LauncherCmd -Force
    Write-Ok "Removed $LauncherCmd"
} else {
    Write-Info "Launcher not found - nothing to do"
}

# --- 4. Optional cleanup ------------------------------------------------------
Write-Step "Optional cleanup"

if ($RemoveVenv) {
    if (Test-Path $VenvDir) {
        Remove-Item $VenvDir -Recurse -Force
        Write-Ok "Removed venv: $VenvDir"
    } else { Write-Info "venv not present" }
} else { Write-Info "venv kept (use -RemoveVenv to delete)" }

if ($RemoveStatic) {
    if (Test-Path $StaticDir) {
        Remove-Item $StaticDir -Recurse -Force
        Write-Ok "Removed static build: $StaticDir"
    } else { Write-Info "static/ not present" }
} else { Write-Info "static/ kept (use -RemoveStatic to delete)" }

if ($RemoveEnv) {
    if (Test-Path $EnvFile) {
        Remove-Item $EnvFile -Force
        Write-Ok "Removed $EnvFile"
    } else { Write-Info ".env not present" }
} else { Write-Info ".env kept (use -RemoveEnv to delete)" }

if ($RemoveData) {
    Write-Warn "Removing $DataDir (API token, server log, web UI data)!"
    if (Test-Path $DataDir) {
        Remove-Item $DataDir -Recurse -Force
        Write-Ok "Removed data dir: $DataDir"
    } else { Write-Info "data dir not present" }
} else { Write-Info "data dir kept (use -RemoveData to delete; it contains the API token)" }

Write-Host ""
Write-Ok "Uninstall complete"
exit 0
