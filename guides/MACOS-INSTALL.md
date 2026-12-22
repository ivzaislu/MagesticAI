# OpenMagic AI - macOS Native Installation Guide

How to run the full OpenMagic AI stack natively on macOS.

---

## Overview

On macOS the production layout is simpler than the development one: a **single
uvicorn process** serves both the REST/WebSocket API and the built SPA from
`apps/web-server/static/`. No Node.js is needed at runtime — only at install
time (frontend build).

| Component | Technology | Port | Purpose |
|-----------|------------|------|---------|
| web-server | FastAPI + uvicorn | 3101 | REST API, WebSocket, serves the SPA |
| backend agents | Python (same venv) | N/A | Planner / Coder / QA orchestration |

The installer registers a per-user **launchd LaunchAgent** (`ai.openmagic.web`)
so the server starts automatically at login and is restarted by launchd if it
crashes (`KeepAlive`).

---

## Prerequisites

| Software | Version | Installation Check | Install (Homebrew) |
|----------|---------|--------------------|--------------------|
| **Python** | 3.12+ | `python3 --version` | `brew install python@3.12` |
| **Node.js** | 18+ | `node --version` | `brew install node` |
| **npm** | 9+ | `npm --version` | (comes with Node.js) |
| **Git** | 2.30+ | `git --version` | `brew install git` (or Xcode CLT) |

> Node.js and npm are only used by the installer for the frontend production
> build. After installation you can remove them if you do not develop.

`curl` and `openssl` ship with macOS and are used by the installer for the
smoke tests and token generation.

---

## Installation

From a Terminal prompt (no administrator rights required):

```bash
cd "path/to/OpenMagic AI"
chmod +x ./scripts/install-macos.sh
./scripts/install-macos.sh
```

Options:

```bash
# Use a different port
./scripts/install-macos.sh --port 3111
```

The installer is **idempotent**: running it again is safe. An existing virtual
environment is reused, an existing `.env` and API token are never overwritten,
the LaunchAgent plist is re-written and re-loaded in place, and the frontend
is rebuilt.

### What the installer does

1. Verifies Python 3.12+, Node.js, npm and curl are available (Homebrew paths
   `/opt/homebrew/bin` and `/usr/local/bin` are added to `PATH` first);
   reclaims port 3101 if a leftover server of ours still holds it (foreign
   processes abort the run with exit code 8).
2. Creates a virtual environment at `apps/web-server/.venv` and installs
   `apps/web-server/requirements.txt` plus `apps/backend/requirements.txt`
   into the **same** venv (the web server spawns backend scripts —
   `run.py`, `spec_runner.py` — with its own `sys.executable`), then
   explicitly installs `pyyaml` (an undeclared backend import) and validates
   both entrypoints import cleanly. `requirements-claude.txt` is
   intentionally skipped: the Claude Agent SDK is optional in this
   OpenAI-first fork.
3. Generates an API token at `~/.openmagic-ai/.token` (32 random bytes,
   base64url, mode 600; kept if it already exists).
4. Creates `apps/web-server/.env` (`APP_HOST=127.0.0.1`, `APP_PORT=3101`,
   `APP_DEBUG=false`, `APP_TRUST_LOCALHOST=true`) unless one already exists.
   With `APP_TRUST_LOCALHOST=true` the web UI opened on this machine skips the
   API-token prompt entirely (loopback clients are trusted); remote clients on
   the network still need the token. If you have an older `.env`, add
   `APP_TRUST_LOCALHOST=true` manually.
5. Builds the frontend: `npm ci` at the repo root (npm-workspaces lockfile;
   falls back to `npm install` when no lockfile is present) and `npm run
   build` in `apps/frontend-web`. Vite writes the production bundle directly
   into `apps/web-server/static/` (`base: '/'`, matching the StaticFiles
   mount). The installer then validates `static/index.html` and its asset
   references.
6. Writes `~/Library/LaunchAgents/ai.openmagic.web.plist` (overwritten on
   every run) and loads it into the per-user GUI domain:
   `launchctl bootout` → `launchctl bootstrap` → `launchctl kickstart -k`.
   The agent runs
   `<venv>/bin/python -m uvicorn server.main:app --host 127.0.0.1 --port 3101`
   with `apps/web-server` as the working directory, `RunAtLoad` and
   `KeepAlive` enabled, and stdout/stderr redirected to the log file.
7. Runs smoke checks against `http://127.0.0.1:3101` (up to 30 s):
   `/api/health` → 200, SPA at `/` → 200 text/html, `/api/projects` → 401 or
   200 without a token (TRUST_LOCALHOST) and 200 with
   `Authorization: Bearer <token>`.

Server logs: `~/.openmagic-ai/web-server.log`.

---

## Usage

After installation (and after every login), open:

```
http://127.0.0.1:3101
```

The web UI reads the token automatically. For direct API access:

```bash
TOKEN="$(cat ~/.openmagic-ai/.token)"
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:3101/api/projects
```

### Managing the server

```bash
# Status (state, last exit code, PID)
launchctl print gui/$UID/ai.openmagic.web

# Tail the log
tail -f ~/.openmagic-ai/web-server.log

# Restart now (e.g. after editing .env)
launchctl kickstart -k gui/$UID/ai.openmagic.web

# Stop until next login (KeepAlive will NOT restart it once booted out)
launchctl bootout gui/$UID/ai.openmagic.web

# Start again without re-running the installer
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/ai.openmagic.web.plist
```

---

## Updating

```bash
git pull
./scripts/install-macos.sh
```

The installer reuses the venv and token, refreshes dependencies, rebuilds the
frontend, rewrites the plist and restarts the server via `kickstart -k`.

---

## Uninstallation

```bash
./scripts/uninstall-macos.sh
```

Stops and unloads the LaunchAgent, removes its plist and kills a leftover
server process — but **only** if it was started from `apps/web-server/.venv`.
By default it does **not** touch the venv, the build, `.env` or the token.
Optional cleanup flags:

```bash
./scripts/uninstall-macos.sh --remove-venv --remove-static --remove-env --remove-data
```

`--remove-data` deletes `~/.openmagic-ai/` (API token, server log, web UI
data) — use with care. If you installed on a non-default port, pass the same
port so the leftover-process check looks at the right one:

```bash
./scripts/uninstall-macos.sh --port 3111
```

---

## Troubleshooting

| Issue | Solution |
|-------|----------|
| Port 3101 already in use | Another process holds the port (the installer aborts with exit code 8). Find it with `lsof -nP -iTCP:3101 -sTCP:LISTEN`, stop it, or install with `--port <other>`. |
| `python3` too old (< 3.12) | `brew install python@3.12` and re-run; the installer prepends `/opt/homebrew/bin` and `/usr/local/bin` to `PATH`, so a Homebrew python takes precedence. |
| Script downloaded via browser won't run (Gatekeeper / quarantine) | Remove the quarantine attribute: `xattr -d com.apple.quarantine ./scripts/install-macos.sh` (same for `uninstall-macos.sh`), or clone the repo with git instead of downloading a zip. |
| `launchctl bootstrap` fails with "Bootstrap failed: 5: Input/output error" | The job is already loaded in the GUI domain. Run `launchctl bootout gui/$UID/ai.openmagic.web` and re-run the installer. |
| Server does not start after login | Check `launchctl print gui/$UID/ai.openmagic.web` (look at `state` and `last exit code`) and the log `~/.openmagic-ai/web-server.log`. |
| Frontend build fails | Node.js 18+ required; delete `node_modules` and re-run the installer. |
| API returns 401 | The UI stores the token in browser localStorage; re-open the UI or re-enter the token from `~/.openmagic-ai/.token`. |

---

## Not verified on a real macOS

The installer and uninstaller in this guide were written and statically
checked (`bash -n`, shellcheck where available) but **have not been executed
on a live macOS system** — no Mac is available on the current dev stand.
launchd domain handling (`gui/$UID`), `lsof`/`ps` process attribution and the
smoke-test sequence follow the well-established patterns above, but a first
real-machine run (or CI on a macOS runner) is still needed before treating
this guide as battle-tested. Please report anything that misbehaves.

---

## Known limitations

- **Claude models are not installed by default** — `requirements-claude.txt`
  is optional. To use Claude models, run in the same venv:
  `apps/web-server/.venv/bin/python -m pip install -r apps/backend/requirements-claude.txt`.
- The LaunchAgent runs in the per-user GUI domain: the server only runs while
  you are logged in (same behaviour as the Windows Scheduled Task). A
  system-wide daemon (`/Library/LaunchDaemons`) would need root and is out of
  scope for this single-user installer.