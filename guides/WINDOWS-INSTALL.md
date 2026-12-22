# OpenMagic AI - Windows Native Installation Guide

How to run the full OpenMagic AI stack natively on Windows (no WSL required).

---

## Overview

On Windows the production layout is simpler than the development one: a **single
uvicorn process** serves both the REST/WebSocket API and the built SPA from
`apps/web-server/static/`. No Node.js is needed at runtime — only at install
time (frontend build).

| Component | Technology | Port | Purpose |
|-----------|------------|------|---------|
| web-server | FastAPI + uvicorn | 3101 | REST API, WebSocket, serves the SPA |
| backend agents | Python (same venv) | N/A | Planner / Coder / QA orchestration |

The installer registers a Scheduled Task so the server starts automatically at
logon.

---

## Prerequisites

| Software | Version | Installation Check |
|----------|---------|--------------------|
| **Python** | 3.12+ | `python --version` |
| **Node.js** | 18+ | `node --version` |
| **npm** | 9+ | `npm --version` |
| **Git** | 2.30+ | `git --version` |

> Node.js and npm are only used by the installer for the frontend production
> build. After installation you can delete them if you do not develop.

---

## Installation

From a PowerShell prompt (no administrator rights required):

```powershell
cd "path\to\OpenMagic AI"
powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1
```

Options:

```powershell
# Use a different port
.\scripts\install-windows.ps1 -Port 3111
```

The installer is **idempotent**: running it again is safe. An existing virtual
environment is reused, an existing `.env` and API token are never overwritten,
and the Scheduled Task is re-registered in place.

### What the installer does

1. Verifies Python 3.12+ and Node.js/npm are available; reclaims port 3101 if
   a leftover server of ours still holds it (foreign processes abort the run).
2. Creates a virtual environment at `apps\web-server\.venv` and installs
   `apps\web-server\requirements.txt` plus `apps\backend\requirements.txt`
   into the **same** venv (the web server spawns backend scripts —
   `run.py`, `spec_runner.py` — with its own `sys.executable`), then validates
   both entrypoints import cleanly. `requirements-claude.txt` is intentionally
   skipped: the Claude Agent SDK is optional in this OpenAI-first fork.
3. Generates an API token at `%USERPROFILE%\.openmagic-ai\.token` (kept if it
   already exists).
4. Creates `apps\web-server\.env` (`APP_HOST=127.0.0.1`, `APP_PORT=3101`,
   `APP_DEBUG=false`, `APP_TRUST_LOCALHOST=true`) unless one already exists.
   With `APP_TRUST_LOCALHOST=true` the web UI opened on this machine skips the
   API-token prompt entirely (loopback clients are trusted); remote clients on
   the network still need the token. If you have an older `.env`, add
   `APP_TRUST_LOCALHOST=true` manually.
5. Builds the frontend: `npm ci` at the repo root (npm-workspaces lockfile)
   and `npm run build` in `apps\frontend-web`. Vite writes the production
   bundle directly into `apps\web-server\static\` (`base: '/'`, matching the
   StaticFiles mount).
6. Registers the Scheduled Task **OpenMagicWeb** (current user, at logon, no
   elevation needed). The task runs a small launcher
   (`%USERPROFILE%\.openmagic-ai\run-web-server.cmd`) which starts
   `python -m uvicorn server.main:app --host 127.0.0.1 --port 3101` and
   appends output to the log file. If task registration is unavailable, a
   startup-folder shortcut is used instead.
7. Starts the server and runs smoke checks: `/api/health` → 200, SPA at `/` →
   200 text/html, `/api/projects` → 401 without a token and 200 with
   `Authorization: Bearer <token>`.

Server logs: `%USERPROFILE%\.openmagic-ai\web-server.log`.

---

## Usage

After installation (and after every logon), open:

```
http://127.0.0.1:3101
```

The web UI reads the token automatically. For direct API access:

```powershell
$token = Get-Content "$env:USERPROFILE\.openmagic-ai\.token"
Invoke-RestMethod -Headers @{ Authorization = "Bearer $token" } `
  http://127.0.0.1:3101/api/projects
```

### Managing the server

```powershell
# Status
Get-ScheduledTask -TaskName OpenMagicWeb

# Start / stop now
Start-ScheduledTask -TaskName OpenMagicWeb
Stop-ScheduledTask  -TaskName OpenMagicWeb   # stops uvicorn (task restarts at next logon)
```

---

## Updating

```powershell
git pull
.\scripts\install-windows.ps1
```

The installer reuses the venv and token, refreshes dependencies, rebuilds the
frontend, and restarts the server.

---

## Uninstallation

```powershell
.\scripts\uninstall-windows.ps1
```

Stops the server, removes the Scheduled Task (and the startup shortcut) and
the generated launcher. By default it does **not** touch the venv, the build,
`.env` or the token. Optional cleanup flags:

```powershell
.\scripts\uninstall-windows.ps1 -RemoveVenv -RemoveStatic -RemoveEnv -RemoveData
```

`-RemoveData` deletes `%USERPROFILE%\.openmagic-ai\` (token, logs, web UI
data) — use with care.

---

## Troubleshooting

| Issue | Solution |
|-------|----------|
| Port 3101 already in use | Another process (or a WSL distro with port forwarding) holds the port. Stop it or install with `-Port <other>`. |
| Task does not start after logon | Check `Get-ScheduledTask -TaskName OpenMagicWeb` state and the log file `%USERPROFILE%\.openmagic-ai\web-server.log`. |
| `python` not found | Install Python 3.12+ from python.org and check "Add to PATH". |
| Frontend build fails | Node.js 18+ required; delete `node_modules` and re-run the installer. |
| API returns 401 | The UI stores the token in browser localStorage; re-open the UI or re-enter the token from `%USERPROFILE%\.openmagic-ai\.token`. |

---

## Known limitations on Windows

- **Agent runs and the in-app terminal need extra work.** The PTY layer
  (`agent_service.py` imports the Unix-only `pty` module; the default shell is
  `/bin/bash`) does not exist on Windows natively. Server, API and SPA work
  fine; launching build/QA tasks and the terminal UI will require a ConPTY
  implementation or a graceful no-TTY fallback (tracked in the project
  backlog).
- **Claude models are not installed by default** — `requirements-claude.txt`
  is optional. To use Claude models, run in the same venv:
  `apps\web-server\.venv\Scripts\python.exe -m pip install -r apps\backend\requirements-claude.txt`.

---

## Coexistence with WSL

This installation assumes Windows is the primary host for the web stack. If a
WSL distribution also runs the stack (systemd units `openmagic-web` /
`openmagic-frontend`), its localhost forwarding will collide with ports
3100/3101. Disable it inside WSL:

```bash
sudo systemctl disable --now openmagic-web openmagic-frontend
```

---

## Other platforms

- **Linux** (native, systemd): see [LINUX-INSTALL.md](LINUX-INSTALL.md)
- **macOS** (native, launchd): see [MACOS-INSTALL.md](MACOS-INSTALL.md)