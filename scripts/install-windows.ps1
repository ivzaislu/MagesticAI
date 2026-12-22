# =============================================================================
# OpenMagic AI - Windows full-stack installer (idempotent)
#
# Installs and starts the web stack on Windows:
#   - Python venv for apps/web-server (web-server + backend dependencies,
#     because agent_service.py launches backend run.py / spec_runner.py
#     through the web-server venv's sys.executable)
#   - API token in ~/.openmagic-ai/.token (never overwritten)
#   - apps/web-server/.env (never overwritten)
#   - Production frontend build -> apps/web-server/static (vite outDir)
#   - Autostart at logon (Scheduled Task "OpenMagicWeb", fallback: startup
#     folder shortcut)
#   - Smoke tests against http://127.0.0.1:<Port>
#
# Re-running is safe: existing venv/.env/token are kept, the scheduled task
# is re-registered, the frontend is rebuilt.
#
# Usage:  powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 [-Port 3101]
#
# Exit codes:
#   0 success
#   1 prerequisite missing/too old (python/node/npm)
#   2 venv creation or pip install failure
#   3 backend entrypoint import validation failure
#   4 frontend dependency install / build failure
#   5 static output validation failure
#   6 autostart registration failure
#   7 smoke test failure
#   8 port occupied by a foreign process
# =============================================================================

[CmdletBinding()]
param(
    [int]$Port = 3101
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# --- Paths -------------------------------------------------------------------
$RepoRoot     = Split-Path -Parent $PSScriptRoot
$WebServerDir = Join-Path $RepoRoot 'apps\web-server'
$BackendDir   = Join-Path $RepoRoot 'apps\backend'
$FrontendDir  = Join-Path $RepoRoot 'apps\frontend-web'
$StaticDir    = Join-Path $WebServerDir 'static'
$VenvDir      = Join-Path $WebServerDir '.venv'
$VenvPython   = Join-Path $VenvDir 'Scripts\python.exe'
$DataDir      = Join-Path $env:USERPROFILE '.openmagic-ai'
$TokenFile    = Join-Path $DataDir '.token'
$ServerLog    = Join-Path $DataDir 'web-server.log'
$LauncherCmd  = Join-Path $DataDir 'run-web-server.cmd'
$StartupDir   = [Environment]::GetFolderPath('Startup')
$StartupLink  = Join-Path $StartupDir 'OpenMagicWeb.lnk'
$TaskName     = 'OpenMagicWeb'
$BaseUrl      = "http://127.0.0.1:$Port"

function Write-Step([string]$msg)  { Write-Host ""; Write-Host "==> $msg" -ForegroundColor Cyan }
function Write-Ok([string]$msg)    { Write-Host "    [OK] $msg" -ForegroundColor Green }
function Write-Info([string]$msg)  { Write-Host "    $msg" }
function Write-Warn([string]$msg)  { Write-Host "    [WARN] $msg" -ForegroundColor Yellow }

# Run a native command with merged stderr under $ErrorActionPreference='Stop'.
# PS 5.1 turns redirected native stderr lines into ErrorRecords; with EAP=Stop
# the first one (e.g. an npm warning) becomes a TERMINATING error. Temporarily
# relax EAP so warnings don't kill the install; the real signal is $LASTEXITCODE.
function Invoke-Native {
    param([string]$FilePath, [string[]]$ArgumentList)
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $FilePath @ArgumentList 2>&1 | Out-Host
        return $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

function Fail([int]$code, [string]$msg) {
    Write-Host ""
    Write-Host "[FAIL] $msg" -ForegroundColor Red
    Write-Host "Exit code: $code"
    exit $code
}

Write-Host "=============================================================="
Write-Host " OpenMagic AI - Windows installer (port $Port)"
Write-Host " Repo: $RepoRoot"
Write-Host "=============================================================="

# =============================================================================
# Step 0: port availability (idempotent re-run: reclaim our own port)
# =============================================================================
Write-Step "Step 0/8: Checking port $Port"

$existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existingTask) {
    Write-Info "Scheduled task '$TaskName' already exists - stopping it before re-install"
    try {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
    } catch { Write-Warn "Could not stop task: $($_.Exception.Message)" }
}

$listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($listener) {
    $procId = $listener.OwningProcess
    $proc = Get-Process -Id $procId -ErrorAction SilentlyContinue
    $procPath = if ($proc) { $proc.Path } else { '<unknown>' }
    if ($procPath -like "$VenvDir*") {
        Write-Warn "Port $Port is held by a leftover venv python (PID $procId) - stopping it"
        Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
    } else {
        Fail 8 "Port $Port is occupied by a foreign process (PID $procId, $procPath). Free the port and re-run."
    }
}
$listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($listener) { Fail 8 "Port $Port is still occupied after cleanup." }
Write-Ok "Port $Port is free"

# =============================================================================
# Step 1: prerequisites
# =============================================================================
Write-Step "Step 1/8: Checking prerequisites (python >= 3.12, node, npm)"

$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pythonCmd) { Fail 1 "python not found in PATH. Install Python 3.12+ from https://www.python.org/downloads/ (check 'Add to PATH')." }

$pyVersionRaw = (& python -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null)
if (-not $pyVersionRaw) { Fail 1 "'python -c' failed - the python command is broken: $($pythonCmd.Source)" }
$pyParts = $pyVersionRaw.Trim().Split('.')
if ([int]$pyParts[0] -lt 3 -or ([int]$pyParts[0] -eq 3 -and [int]$pyParts[1] -lt 12)) {
    Fail 1 "Python $pyVersionRaw is too old. OpenMagic AI requires Python >= 3.12 (backend needs it for graphiti/LadybugDB)."
}
Write-Ok "Python $pyVersionRaw ($($pythonCmd.Source))"

$nodeCmd = Get-Command node -ErrorAction SilentlyContinue
if (-not $nodeCmd) { Fail 1 "node not found in PATH. Install Node.js (LTS) from https://nodejs.org/" }
$nodeVersion = (& node --version).Trim()
Write-Ok "Node $nodeVersion"

$npmCmd = Get-Command npm.cmd -ErrorAction SilentlyContinue
if (-not $npmCmd) { Fail 1 "npm.cmd not found in PATH (comes with Node.js)." }
$npmVersion = (& npm.cmd --version 2>$null)
Write-Ok "npm $npmVersion"

# =============================================================================
# Step 2: venv + dependencies
# =============================================================================
Write-Step "Step 2/8: Preparing Python venv at $VenvDir"

if (-not (Test-Path $VenvPython)) {
    Write-Info "Creating venv (first run)..."
    & python -m venv $VenvDir
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $VenvPython)) {
        Fail 2 "Failed to create venv at $VenvDir (exit $LASTEXITCODE)"
    }
    Write-Ok "venv created"
} else {
    Write-Ok "venv already exists - reusing (idempotent)"
}

$pyArgsCommon = @('-m', 'pip', 'install', '--disable-pip-version-check', '--no-input')

Write-Info "Installing web-server requirements (FastAPI, uvicorn, sqlalchemy, ...)"
& $VenvPython @pyArgsCommon -r (Join-Path $WebServerDir 'requirements.txt')
if ($LASTEXITCODE -ne 0) { Fail 2 "pip install of apps/web-server/requirements.txt failed (exit $LASTEXITCODE)" }
Write-Ok "web-server requirements installed"

# The web-server launches backend scripts (run.py, runners/spec_runner.py)
# through sys.executable == this venv's python (see server/services/
# agent_service.py), so the backend dependency set must live in the SAME venv:
#   python-dotenv, pydantic, jinja2, tree-sitter(+py/js/ts),
#   graphiti-core + real_ladybug (memory), google-generativeai.
# claude-agent-sdk is OPTIONAL in this OpenAI-first fork and intentionally
# skipped (requirements-claude.txt); core/client.py guards its import.
Write-Info "Installing backend requirements into the same venv (agent_service uses sys.executable)"
& $VenvPython @pyArgsCommon -r (Join-Path $BackendDir 'requirements.txt')
if ($LASTEXITCODE -ne 0) { Fail 2 "pip install of apps/backend/requirements.txt failed (exit $LASTEXITCODE)" }
Write-Ok "backend requirements installed"

# PyYAML is imported by backend modules (analysis/ci_discovery.py,
# services/orchestrator.py) but is NOT declared in apps/backend/requirements.txt.
# Install it explicitly so those paths work from this venv.
Write-Info "Installing pyyaml (undeclared backend import: analysis/ci_discovery, services/orchestrator)"
& $VenvPython @pyArgsCommon "pyyaml>=6.0"
if ($LASTEXITCODE -ne 0) { Fail 2 "pip install pyyaml failed (exit $LASTEXITCODE)" }
Write-Ok "pyyaml installed"

# =============================================================================
# Step 3: validate backend entrypoints import cleanly with the venv python
# =============================================================================
Write-Step "Step 3/8: Validating backend entrypoints (run.py, spec_runner.py --help)"

foreach ($entry in @((Join-Path $BackendDir 'run.py'), (Join-Path $BackendDir 'runners\spec_runner.py'))) {
    $out = (& $VenvPython $entry --help 2>&1 | Out-String)
    if ($LASTEXITCODE -ne 0) {
        Write-Host $out
        Fail 3 "Backend entrypoint '$entry' failed to start with the venv python (exit $LASTEXITCODE). Check missing dependencies above."
    }
    Write-Ok "$(Split-Path $entry -Leaf) imports OK"
}

# =============================================================================
# Step 4: API token (~/.openmagic-ai/.token - never overwrite)
# =============================================================================
Write-Step "Step 4/8: API token ($TokenFile)"

if (-not (Test-Path $DataDir)) {
    New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
    Write-Info "Created data directory $DataDir"
}

if (Test-Path $TokenFile) {
    $apiToken = (Get-Content $TokenFile -Raw).Trim()
    Write-Ok "Token already exists - keeping it (prefix: $($apiToken.Substring(0, [Math]::Min(6, $apiToken.Length)))...)"
} else {
    $bytes = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $apiToken = [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('/', '-').Replace('+', '_')
    [System.IO.File]::WriteAllText($TokenFile, $apiToken, (New-Object System.Text.UTF8Encoding($false)))
    Write-Ok "Generated new token -> $TokenFile (prefix: $($apiToken.Substring(0, 6))...)"
}

# =============================================================================
# Step 5: apps/web-server/.env (never overwrite)
# =============================================================================
Write-Step "Step 5/8: Web-server .env ($WebServerDir\.env)"

$envFile = Join-Path $WebServerDir '.env'
if (Test-Path $envFile) {
    Write-Ok ".env already exists - keeping it"
    $envPortLine = Select-String -Path $envFile -Pattern '^\s*APP_PORT\s*=' | Select-Object -First 1
    if ($envPortLine -and $envPortLine.Line -notmatch "=\s*$Port\s*$") {
        Write-Warn ".env sets APP_PORT=$($envPortLine.Line.Split('=')[1].Trim()) but installer port is $Port - the scheduled task uses --port $Port explicitly"
    }
} else {
    $envContent = @"
# OpenMagic AI Web Server configuration
# Generated by scripts/install-windows.ps1 (safe to edit; installer won't overwrite)

# Server settings
APP_HOST=127.0.0.1
APP_PORT=$Port
APP_DEBUG=false

# Local single-user install: no API token prompt for browser on this machine.
# The server still requires a token from non-loopback clients.
APP_TRUST_LOCALHOST=true

# Authentication: token is read from ~/.openmagic-ai/.token automatically.
# To pin a custom token instead, uncomment and set:
# APP_API_TOKEN=

# LLM provider (OpenAI-first). Uncomment and fill in your endpoint/key:
# OPENAI_COMPATIBLE_BASE_URL=https://api.openai.com
# OPENAI_COMPATIBLE_API_KEY=sk-xxxxxxxx
"@
    [System.IO.File]::WriteAllText($envFile, $envContent, (New-Object System.Text.UTF8Encoding($false)))
    Write-Ok ".env created (APP_HOST=127.0.0.1, APP_PORT=$Port, APP_DEBUG=false)"
}

# =============================================================================
# Step 6: frontend production build -> apps/web-server/static
# =============================================================================
Write-Step "Step 6/8: Building frontend (npm workspaces) -> $StaticDir"

# This repo is an npm workspaces monorepo: the lockfile (package-lock.json,
# tracked in git) and hoisted node_modules live at the REPO ROOT, so npm ci
# must run from the root; the build then runs in apps/frontend-web.
Push-Location $RepoRoot
try {
    if (Test-Path (Join-Path $RepoRoot 'package-lock.json')) {
        Write-Info "Root package-lock.json found - npm ci (workspaces)"
        $code = Invoke-Native -FilePath 'npm.cmd' -ArgumentList @('ci', '--no-audit', '--no-fund')
        if ($code -ne 0) { Fail 4 "npm ci failed (exit $code)" }
    } else {
        Write-Info "No root package-lock.json - npm install (workspaces)"
        $code = Invoke-Native -FilePath 'npm.cmd' -ArgumentList @('install', '--no-audit', '--no-fund')
        if ($code -ne 0) { Fail 4 "npm install failed (exit $code)" }
    }
    Write-Ok "npm dependencies ready"

    Write-Info "Running production build (tsc && vite build)..."
    # vite.config.ts: build.outDir = ../web-server/static, emptyOutDir = true,
    # base defaults to '/' which matches StaticFiles mount at '/' in server/main.py.
    Push-Location $FrontendDir
    try {
        $code = Invoke-Native -FilePath 'npm.cmd' -ArgumentList @('run', 'build')
        if ($code -ne 0) { Fail 4 "Frontend build failed (exit $code)" }
    } finally {
        Pop-Location
    }
} finally {
    Pop-Location
}

# Validate build output
$indexHtml = Join-Path $StaticDir 'index.html'
if (-not (Test-Path $indexHtml)) { Fail 5 "Build finished but $indexHtml is missing" }
$assetDir = Join-Path $StaticDir 'assets'
if (-not (Test-Path $assetDir)) { Fail 5 "Build finished but $assetDir is missing" }
$assetCount = (Get-ChildItem $assetDir -File -Recurse | Measure-Object).Count
$indexContent = Get-Content $indexHtml -Raw
if ($indexContent -notmatch '"/assets/|''/assets/|\./assets/') {
    Fail 5 "index.html does not reference /assets/ - vite base path may be wrong for the '/' mount"
}
Write-Ok "static/ validated: index.html + $assetCount asset files (base path '/')"

# =============================================================================
# Step 7: autostart (Scheduled Task, fallback: startup folder shortcut)
# =============================================================================
Write-Step "Step 7/8: Registering autostart ($TaskName)"

# Launcher wrapper: scheduled task actions cannot redirect stdout/stderr,
# so the task runs this .cmd which appends server output to the log file.
$launcherContent = @"
@echo off
rem OpenMagic AI web server launcher (generated by scripts/install-windows.ps1)
cd /d "$WebServerDir"
set PYTHONIOENCODING=utf-8
"$VenvPython" -m uvicorn server.main:app --host 127.0.0.1 --port $Port >> "$ServerLog" 2>&1
"@
[System.IO.File]::WriteAllText($LauncherCmd, $launcherContent, (New-Object System.Text.UTF8Encoding($false)))
Write-Ok "Launcher written: $LauncherCmd (log: $ServerLog)"

# Remove previous registration (idempotent)
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Info "Previous scheduled task removed"
}

$autostartMethod = $null
try {
    $action = New-ScheduledTaskAction -Execute $LauncherCmd -WorkingDirectory $WebServerDir
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    # Interactive logon type = run as current user without stored password -> no elevation needed
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -MultipleInstances IgnoreNew `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
        -StartWhenAvailable
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -Principal $principal -Settings $settings `
        -Description "OpenMagic AI web server (FastAPI/uvicorn on 127.0.0.1:$Port)" | Out-Null
    $autostartMethod = "scheduled-task"
    Write-Ok "Scheduled task '$TaskName' registered (trigger: AT LOGON, current user, no elevation)"
} catch {
    Write-Warn "Register-ScheduledTask failed: $($_.Exception.Message)"
    Write-Info "Falling back to a shortcut in the startup folder ($StartupDir)"
    try {
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut($StartupLink)
        $shortcut.TargetPath = $LauncherCmd
        $shortcut.WorkingDirectory = $WebServerDir
        $shortcut.WindowStyle = 7   # minimized
        $shortcut.Description = "OpenMagic AI web server"
        $shortcut.Save()
        $autostartMethod = "startup-shortcut"
        Write-Ok "Startup shortcut created: $StartupLink"
    } catch {
        Fail 6 "Both scheduled task and startup-folder fallback failed: $($_.Exception.Message)"
    }
}

# =============================================================================
# Step 8: smoke test
# =============================================================================
Write-Step "Step 8/8: Smoke test against $BaseUrl"

function Invoke-HttpProbe([string]$Url, [hashtable]$Headers = $null) {
    try {
        $params = @{ Uri = $Url; UseBasicParsing = $true; TimeoutSec = 10 }
        if ($Headers) { $params.Headers = $Headers }
        $resp = Invoke-WebRequest @params
        return @{ Code = [int]$resp.StatusCode; ContentType = $resp.Headers['Content-Type'] }
    } catch {
        $resp = $_.Exception.Response
        if ($resp) {
            try { return @{ Code = [int]$resp.StatusCode; ContentType = $null } }
            catch { return @{ Code = -1; ContentType = $null } }
        }
        return @{ Code = -1; ContentType = $null }
    }
}

Write-Info "Starting server ($autostartMethod)..."
if ($autostartMethod -eq 'scheduled-task') {
    Start-ScheduledTask -TaskName $TaskName
} else {
    Start-Process -FilePath $LauncherCmd -WindowStyle Minimized
}

$ready = $false
for ($i = 1; $i -le 30; $i++) {
    Start-Sleep -Seconds 1
    $probe = Invoke-HttpProbe "$BaseUrl/api/health"
    if ($probe.Code -eq 200) { $ready = $true; Write-Ok "Server is ready after $i s"; break }
    Write-Host "    waiting... ($i/30)"
}

if (-not $ready) {
    Write-Warn "Server did not become ready in 30 s. Last log lines:"
    if (Test-Path $ServerLog) { Get-Content $ServerLog -Tail 20 | Write-Host }
    if ($autostartMethod -eq 'scheduled-task') { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue }
    Fail 7 "Smoke test: server did not respond on $BaseUrl/api/health within 30 s"
}

$smokeFailures = 0

# 1) GET / -> 200 text/html (SPA index from static/)
$r = Invoke-HttpProbe "$BaseUrl/"
if ($r.Code -eq 200 -and $r.ContentType -match 'text/html') {
    Write-Ok "GET /            -> 200 text/html"
} else {
    Write-Warn "GET /            -> $($r.Code) $($r.ContentType) (expected 200 text/html)"
    $smokeFailures++
}

# 2) GET /api/projects without token -> 401 (auth enforced) or 200
#    (APP_TRUST_LOCALHOST=true: loopback clients are trusted, no token needed)
$r = Invoke-HttpProbe "$BaseUrl/api/projects"
if ($r.Code -eq 401) {
    Write-Ok "GET /api/projects -> 401 without token (auth works)"
} elseif ($r.Code -eq 200) {
    Write-Ok "GET /api/projects -> 200 without token (TRUST_LOCALHOST: loopback trusted)"
} else {
    Write-Warn "GET /api/projects -> $($r.Code) (expected 401 or 200)"
    $smokeFailures++
}

# 3) GET /api/projects with Bearer token -> 200
$r = Invoke-HttpProbe "$BaseUrl/api/projects" @{ Authorization = "Bearer $apiToken" }
if ($r.Code -eq 200) {
    Write-Ok "GET /api/projects -> 200 with Bearer token"
} else {
    Write-Warn "GET /api/projects -> $($r.Code) with Bearer token (expected 200)"
    $smokeFailures++
}

# 4) GET /api/health -> 200 (public)
$r = Invoke-HttpProbe "$BaseUrl/api/health"
if ($r.Code -eq 200) {
    Write-Ok "GET /api/health   -> 200 (public)"
} else {
    Write-Warn "GET /api/health   -> $($r.Code) (expected 200)"
    $smokeFailures++
}

if ($smokeFailures -gt 0) {
    Write-Warn "Last log lines:"
    if (Test-Path $ServerLog) { Get-Content $ServerLog -Tail 20 | Write-Host }
    Fail 7 "Smoke test finished with $smokeFailures failed check(s)"
}

Write-Host ""
Write-Host "=============================================================="
Write-Host " Installation complete"
Write-Host "=============================================================="
Write-Host " URL:        $BaseUrl"
Write-Host " Token:      $TokenFile"
Write-Host " Server log: $ServerLog"
Write-Host " Autostart:  $autostartMethod ($TaskName)"
Write-Host ""
exit 0
