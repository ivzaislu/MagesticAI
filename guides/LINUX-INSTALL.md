# OpenMagic AI - Linux Installation Guide

How to run the full OpenMagic AI stack natively on Linux (no containers, no
WSL).

---

## Overview

On Linux the production layout is the same as on Windows: a **single uvicorn
process** serves both the REST/WebSocket API and the built SPA from
`apps/web-server/static/`. Node.js is needed only at install time (frontend
build).

| Component | Technology | Port | Purpose |
|-----------|------------|------|---------|
| web-server | FastAPI + uvicorn | 3101 | REST API, WebSocket, serves the SPA |
| backend agents | Python (same venv) | N/A | Planner / Coder / QA orchestration |

The installer registers a **systemd system unit** (`openmagic-web.service`)
that is enabled at boot: the server runs from the moment the machine boots,
independent of login sessions. (A rootless `--user` variant is available via
a flag — see below.)

---

## Prerequisites

| Software | Version | Installation Check |
|----------|---------|--------------------|
| **Python** | 3.12+ | `python3 --version` |
| **Node.js** | 18+ | `node --version` |
| **npm** | 9+ | `npm --version` |
| **Git** | 2.30+ | `git --version` |
| **curl** | any | `curl --version` |

On Ubuntu/Debian:

```bash
sudo apt update
sudo apt install -y python3 python3-venv nodejs npm curl
```

> Python 3.12+ is required (the backend needs it for graphiti/LadybugDB).
> On older Ubuntu releases install `python3.12` from the deadsnakes PPA:
> `sudo add-apt-repository ppa:deadsnakes/ppa && sudo apt install python3.12 python3.12-venv`.

---

## Installation

```bash
git clone https://github.com/ivzaislu/openmagic-ai.git
cd openmagic-ai
chmod +x scripts/install-linux.sh
sudo ./scripts/install-linux.sh            # default: system service on port 3101
```

Options:

| Flag | Default | Meaning |
|------|---------|---------|
| `--port N` | `3101` | API/SPA port |
| `--user` | off | Install a **user** service instead (no sudo needed; see below) |

The installer is **idempotent** — re-running it updates the installation
without destroying your data:

1. Checks prerequisites (Python ≥ 3.12, node, npm, curl) and frees port 3101
   if a leftover server from a previous install is still running.
2. Creates `apps/web-server/.venv` and installs the web-server **and**
   backend requirements into the same venv (the web-server launches backend
   scripts through it). `requirements-claude.txt` is optional and skipped.
3. Validates the backend entrypoints (`run.py`, `spec_runner.py`) import
   cleanly.
4. Generates the API token `~/.openmagic-ai/.token` (existing token is never
   overwritten).
5. Creates `apps/web-server/.env` (existing `.env` is never overwritten).
6. Builds the frontend (`npm ci` at the repo root + `npm run build` in
   `apps/frontend-web`) into `apps/web-server/static/`.
7. Registers the systemd unit and starts it:
   - **default (system):** `/etc/systemd/system/openmagic-web.service`,
     enabled with `systemctl enable --now`. The service runs **as the user
     who ran the installer** (via `SUDO_USER`), so the token and data stay in
     that user's home. Needs sudo.
   - **`--user`:** `~/.config/systemd/user/openmagic-web.service` +
     `systemctl --user enable --now` + `loginctl enable-linger` (so it
     survives logout). No root required, but systemd must be running for the
     user (on WSL: `/etc/wsl.conf` with `[boot] systemd=true`).
8. Runs smoke checks: `/api/health` → 200, SPA at `/` → 200 text/html,
   `/api/projects` → 401 without a token and 200 with `Authorization:
   Bearer <token>`.

---

## Usage

After installation, open:

```
http://127.0.0.1:3101
```

The web UI reads the token automatically. For direct API access:

```bash
token=$(cat ~/.openmagic-ai/.token)
curl -H "Authorization: Bearer $token" http://127.0.0.1:3101/api/projects
```

### Managing the server

```bash
# Status (system mode)
systemctl status openmagic-web
sudo systemctl restart openmagic-web

# Logs (system mode)
sudo journalctl -u openmagic-web -f

# User mode (--user): same commands without sudo, with --user
systemctl --user status openmagic-web
journalctl --user -u openmagic-web -f
```

---

## Updating

```bash
git pull
sudo ./scripts/install-linux.sh
```

The installer reuses the venv and token, refreshes dependencies, rebuilds the
frontend, reinstalls the unit and restarts the server.

---

## Uninstallation

```bash
sudo ./scripts/uninstall-linux.sh
```

Stops and removes the systemd unit. By default it does **not** touch the
venv, the build, `.env` or the token. Optional cleanup flags:

```bash
sudo ./scripts/uninstall-linux.sh --remove-venv --remove-static --remove-env --remove-data
```

`--remove-data` deletes `~/.openmagic-ai/` (token, logs, web UI data) — use
with care.

---

## Troubleshooting

| Issue | Solution |
|-------|----------|
| Port 3101 already in use | A foreign process holds the port; the installer prints its PID and refuses to continue (exit 8). Stop it or install with `--port <other>`. |
| `sudo: ... password required` during install | The installer needs sudo for system-unit operations. Use a user with sudo rights, or install with `--user` (no root). |
| `systemctl daemon-reload failed` / systemd not running | In containers or WSL without systemd, use `--user` if the user systemd instance runs, or run the server manually: `apps/web-server/.venv/bin/python -m uvicorn server.main:app --host 127.0.0.1 --port 3101` (cwd: `apps/web-server`). |
| `Failed to create venv` | Install the venv package: `sudo apt install python3-venv` (or `python3.12-venv`). |
| `pip install` fails on `real-ladybug` / graphiti deps | LadybugDB wheels may lag behind brand-new Python releases (e.g. 3.14). Install `python3.12` (deadsnakes) and re-run the installer so the venv is built with 3.12. |
| Service survives until logout but stops after logout (`--user` mode) | Enable linger: `sudo loginctl enable-linger $USER`. The installer does this automatically when possible. |
| Frontend build fails | Node.js 18+ required; delete `node_modules` and re-run the installer. |
| API returns 401 | The UI stores the token in browser localStorage; re-open the UI or re-enter the token from `~/.openmagic-ai/.token`. |

---

## Known limitations on Linux

- **Claude models are not installed by default** — `requirements-claude.txt`
  is optional. To use Claude models, run in the same venv:
  `apps/web-server/.venv/bin/python -m pip install -r apps/backend/requirements-claude.txt`.
- **System-mode install overwrites an existing
  `/etc/systemd/system/openmagic-web.service`** (e.g. from an older upstream
  deployment). This is intentional — the installer owns that unit name. The
  unrelated `openmagic-frontend.service` is left untouched (and should stay
  disabled: the SPA is served by the web-server itself).

---

## Coexistence with a Windows host

If the stack also runs natively on Windows (Scheduled Task `OpenMagicWeb`),
its localhost forwarding will collide with ports 3100/3101. Keep only one of
the two installations active per machine.