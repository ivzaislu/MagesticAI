#!/usr/bin/env bash
# =============================================================================
# OpenMagic AI - Linux full-stack installer (idempotent)
#
# Installs and starts the web stack on Linux:
#   - Python venv for apps/web-server (web-server + backend dependencies,
#     because agent_service.py launches backend run.py / spec_runner.py
#     through the web-server venv's sys.executable)
#   - API token in ~/.openmagic-ai/.token (never overwritten)
#   - apps/web-server/.env (never overwritten)
#   - Production frontend build -> apps/web-server/static (vite outDir)
#   - Autostart via systemd:
#       default: SYSTEM service  /etc/systemd/system/openmagic-web.service
#                (sudo; the service runs as the invoking user, always up)
#       --user:  user service    ~/.config/systemd/user/openmagic-web.service
#                (no root; requires loginctl enable-linger to survive logout)
#   - Smoke tests against http://127.0.0.1:<Port>
#
# Re-running is safe: existing venv/.env/token are kept, the systemd unit is
# re-installed, the frontend is rebuilt.
#
# Usage:  ./scripts/install-linux.sh [--port 3101] [--user]
#
# Exit codes:
#   0 success
#   1 prerequisite missing/too old (python/node/npm/curl)
#   2 venv creation or pip install failure
#   3 backend entrypoint import validation failure
#   4 frontend dependency install / build failure
#   5 static output validation failure
#   6 autostart registration failure
#   7 smoke test failure
#   8 port occupied by a foreign process
# =============================================================================

set -euo pipefail

# --- Arguments ----------------------------------------------------------------
PORT=3101
SERVICE_MODE="system"   # system | user

while [[ $# -gt 0 ]]; do
    case "$1" in
        --port)
            PORT="${2:?--port requires a value}"
            shift 2
            ;;
        --port=*)
            PORT="${1#*=}"
            shift
            ;;
        --user)
            SERVICE_MODE="user"
            shift
            ;;
        -h|--help)
            grep '^#' "$0" | head -35
            exit 0
            ;;
        *)
            echo "[FAIL] Unknown argument: $1 (try --help)" >&2
            exit 1
            ;;
    esac
done

if ! [[ "$PORT" =~ ^[0-9]+$ ]] || [[ "$PORT" -lt 1 ]] || [[ "$PORT" -gt 65535 ]]; then
    echo "[FAIL] Invalid port: $PORT" >&2
    exit 1
fi

# --- Paths --------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
WEB_SERVER_DIR="$REPO_ROOT/apps/web-server"
BACKEND_DIR="$REPO_ROOT/apps/backend"
FRONTEND_DIR="$REPO_ROOT/apps/frontend-web"
STATIC_DIR="$WEB_SERVER_DIR/static"
VENV_DIR="$WEB_SERVER_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"
DATA_DIR="$HOME/.openmagic-ai"
TOKEN_FILE="$DATA_DIR/.token"
UNIT_NAME="openmagic-web.service"
BASE_URL="http://127.0.0.1:$PORT"

# Service identity: system installs may run under sudo; the service itself
# must run as the INVOKING user (token/data live in that user's home).
RUN_USER="${SUDO_USER:-$(id -un)}"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
RUN_HOME="${RUN_HOME:-$HOME}"

function step() { echo; echo "==> $*"; }
function ok()   { echo "    [OK] $*"; }
function info() { echo "    $*"; }
function warn() { echo "    [WARN] $*"; }
function fail() {
    echo
    echo "[FAIL] $2" >&2
    echo "Exit code: $1" >&2
    exit "$1"
}

echo "=============================================================="
echo " OpenMagic AI - Linux installer (port $PORT, service: $SERVICE_MODE)"
echo " Repo: $REPO_ROOT"
echo "=============================================================="

# =============================================================================
# Step 0: port availability (idempotent re-run: reclaim our own port)
# =============================================================================
step "Step 0/8: Checking port $PORT"

# Stop a previously installed unit so the port is released on re-install.
if [[ "$SERVICE_MODE" == "system" ]]; then
    if systemctl list-unit-files "$UNIT_NAME" --no-legend 2>/dev/null | grep -q .; then
        info "Unit '$UNIT_NAME' already installed - stopping it before re-install"
        sudo systemctl stop "$UNIT_NAME" 2>/dev/null || true
        sleep 2
    fi
else
    systemctl --user stop "$UNIT_NAME" 2>/dev/null || true
fi

# Find PIDs listening on the port.
listener_pids() {
    ss -ltnp "sport = :$PORT" 2>/dev/null | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u || true
}

pids="$(listener_pids)"
for pid in $pids; do
    cmdline="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)"
    if [[ "$cmdline" == *"$VENV_DIR"* ]]; then
        warn "Port $PORT is held by a leftover venv python (PID $pid) - stopping it"
        kill "$pid" 2>/dev/null || sudo kill "$pid" 2>/dev/null || true
        sleep 2
    fi
done
pids="$(listener_pids)"
if [[ -n "$pids" ]]; then
    for pid in $pids; do
        cmdline="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || echo '<unknown>')"
        fail 8 "Port $PORT is occupied by a foreign process (PID $pid: $cmdline). Free the port and re-run."
    done
fi
ok "Port $PORT is free"

# =============================================================================
# Step 1: prerequisites
# =============================================================================
step "Step 1/8: Checking prerequisites (python >= 3.12, node, npm, curl)"

if ! command -v python3 >/dev/null 2>&1; then
    fail 1 "python3 not found in PATH. Install Python 3.12+ (e.g. sudo apt install python3 python3-venv, or python3.12 from the deadsnakes PPA)."
fi
PY_VERSION="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)'; then
    fail 1 "Python $PY_VERSION is too old. OpenMagic AI requires Python >= 3.12 (backend needs it for graphiti/LadybugDB). On Ubuntu: sudo add-apt-repository ppa:deadsnakes/ppa && sudo apt install python3.12 python3.12-venv, then re-run with PATH preferring python3.12."
fi
ok "Python $PY_VERSION ($(command -v python3))"

command -v node >/dev/null 2>&1 || fail 1 "node not found in PATH. Install Node.js (LTS) from https://nodejs.org/ or your distro package manager."
command -v npm  >/dev/null 2>&1 || fail 1 "npm not found in PATH (comes with Node.js)."
command -v curl >/dev/null 2>&1 || fail 1 "curl not found in PATH (needed for smoke tests). Install it (e.g. sudo apt install curl)."
ok "Node $(node --version), npm $(npm --version)"

if [[ "$SERVICE_MODE" == "system" ]]; then
    # Verify sudo is available without hanging on a password prompt in headless
    # environments (WSL, CI, non-interactive SSH).  `sudo -n true` never prompts:
    # it succeeds when credentials are cached or NOPASSWD is configured, and
    # fails otherwise.  Only fall back to an interactive `sudo -v` (which prompts
    # for a password) when a TTY is attached; otherwise fail early with guidance.
    if ! sudo -n true 2>/dev/null; then
        if [[ -t 0 ]]; then
            if ! sudo -v; then
                fail 6 "System-service mode needs sudo. Re-run as a user with sudo rights, or install with --user (no root)."
            fi
        else
            fail 6 "System-service mode needs sudo, but no TTY is available to enter a password and sudo credentials are not cached. Re-run from an interactive terminal, or install with --user (no root)."
        fi
    fi
fi

# =============================================================================
# Step 2: venv + dependencies
# =============================================================================
step "Step 2/8: Preparing Python venv at $VENV_DIR"

if [[ ! -x "$VENV_PY" ]]; then
    info "Creating venv (first run)..."
    if ! python3 -m venv "$VENV_DIR" 2>/tmp/omai-venv.err; then
        cat /tmp/omai-venv.err >&2 || true
        fail 2 "Failed to create venv at $VENV_DIR. On Ubuntu install the venv package first: sudo apt install python3-venv"
    fi
    ok "venv created"
else
    ok "venv already exists - reusing (idempotent)"
fi

PIP_ARGS=(-m pip install --disable-pip-version-check --no-input)

info "Installing web-server requirements (FastAPI, uvicorn, sqlalchemy, ...)"
"$VENV_PY" "${PIP_ARGS[@]}" -r "$WEB_SERVER_DIR/requirements.txt" || fail 2 "pip install of apps/web-server/requirements.txt failed"
ok "web-server requirements installed"

# The web-server launches backend scripts (run.py, spec_runner.py) through
# sys.executable == this venv's python (see server/services/agent_service.py),
# so the backend dependency set must live in the SAME venv.
# claude-agent-sdk is OPTIONAL in this OpenAI-first fork and intentionally
# skipped (requirements-claude.txt); core/client.py guards its import.
info "Installing backend requirements into the same venv (agent_service uses sys.executable)"
"$VENV_PY" "${PIP_ARGS[@]}" -r "$BACKEND_DIR/requirements.txt" || fail 2 "pip install of apps/backend/requirements.txt failed"
ok "backend requirements installed"

# PyYAML is imported by backend modules (analysis/ci_discovery.py,
# services/orchestrator.py) but is NOT declared in apps/backend/requirements.txt.
info "Installing pyyaml (undeclared backend import: analysis/ci_discovery, services/orchestrator)"
"$VENV_PY" "${PIP_ARGS[@]}" "pyyaml>=6.0" || fail 2 "pip install pyyaml failed"
ok "pyyaml installed"

# =============================================================================
# Step 3: validate backend entrypoints import cleanly with the venv python
# =============================================================================
step "Step 3/8: Validating backend entrypoints (run.py, spec_runner.py --help)"

for entry in "$BACKEND_DIR/run.py" "$BACKEND_DIR/runners/spec_runner.py"; do
    if ! (cd "$BACKEND_DIR" && "$VENV_PY" "$entry" --help >/dev/null 2>/tmp/omai-entry.err); then
        cat /tmp/omai-entry.err >&2 || true
        fail 3 "Backend entrypoint '$entry' failed to start with the venv python. Check missing dependencies above."
    fi
    ok "$(basename "$entry") imports OK"
done

# =============================================================================
# Step 4: API token (~/.openmagic-ai/.token - never overwrite)
# =============================================================================
step "Step 4/8: API token ($TOKEN_FILE)"

mkdir -p "$DATA_DIR"
chmod 700 "$DATA_DIR" 2>/dev/null || true

if [[ -f "$TOKEN_FILE" ]]; then
    api_token="$(tr -d '[:space:]' < "$TOKEN_FILE")"
    ok "Token already exists - keeping it (prefix: ${api_token:0:6}...)"
else
    api_token="$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=\n')"
    umask 077
    printf '%s' "$api_token" > "$TOKEN_FILE"
    chmod 600 "$TOKEN_FILE"
    ok "Generated new token -> $TOKEN_FILE (prefix: ${api_token:0:6}...)"
fi

# =============================================================================
# Step 5: apps/web-server/.env (never overwrite)
# =============================================================================
step "Step 5/8: Web-server .env ($WEB_SERVER_DIR/.env)"

env_file="$WEB_SERVER_DIR/.env"
if [[ -f "$env_file" ]]; then
    ok ".env already exists - keeping it"
    env_port="$(grep -E '^\s*APP_PORT\s*=' "$env_file" | head -1 | cut -d= -f2 | tr -d '[:space:]' || true)"
    if [[ -n "$env_port" && "$env_port" != "$PORT" ]]; then
        warn ".env sets APP_PORT=$env_port but installer port is $PORT - the systemd unit passes --port $PORT explicitly"
    fi
else
    cat > "$env_file" <<EOF
# OpenMagic AI Web Server configuration
# Generated by scripts/install-linux.sh (safe to edit; installer won't overwrite)

# Server settings
APP_HOST=127.0.0.1
APP_PORT=$PORT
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
EOF
    ok ".env created (APP_HOST=127.0.0.1, APP_PORT=$PORT, APP_DEBUG=false)"
fi

# =============================================================================
# Step 6: frontend production build -> apps/web-server/static
# =============================================================================
step "Step 6/8: Building frontend (npm workspaces) -> $STATIC_DIR"

# This repo is an npm workspaces monorepo: the lockfile (package-lock.json,
# tracked in git) and hoisted node_modules live at the REPO ROOT, so npm ci
# must run from the root; the build then runs in apps/frontend-web.
cd "$REPO_ROOT"
if [[ -f "$REPO_ROOT/package-lock.json" ]]; then
    info "Root package-lock.json found - npm ci (workspaces)"
    npm ci --no-audit --no-fund || fail 4 "npm ci failed"
else
    info "No root package-lock.json - npm install (workspaces)"
    npm install --no-audit --no-fund || fail 4 "npm install failed"
fi
ok "npm dependencies ready"

info "Running production build (tsc && vite build)..."
# vite.config.ts: build.outDir = ../web-server/static, emptyOutDir = true,
# base defaults to '/' which matches the StaticFiles mount at '/' in server/main.py.
(cd "$FRONTEND_DIR" && npm run build) || fail 4 "Frontend build failed"

# Validate build output
index_html="$STATIC_DIR/index.html"
[[ -f "$index_html" ]] || fail 5 "Build finished but $index_html is missing"
[[ -d "$STATIC_DIR/assets" ]] || fail 5 "Build finished but $STATIC_DIR/assets is missing"
if ! grep -q '/assets/' "$index_html"; then
    fail 5 "index.html does not reference /assets/ - vite base path may be wrong for the '/' mount"
fi
ok "static/ validated: index.html + assets (base path '/')"

# =============================================================================
# Step 7: autostart (systemd)
# =============================================================================
step "Step 7/8: Registering autostart ($UNIT_NAME, mode: $SERVICE_MODE)"

unit_body() {
    cat <<EOF
[Unit]
Description=OpenMagic AI web server (FastAPI/uvicorn on 127.0.0.1:$PORT)
After=network.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$WEB_SERVER_DIR
Environment=HOME=$RUN_HOME
Environment=PYTHONIOENCODING=utf-8
ExecStart=$VENV_PY -m uvicorn server.main:app --host 127.0.0.1 --port $PORT
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
}

unit_body_user() {
    # User unit: no User=/HOME= overrides (runs as the user by definition).
    cat <<EOF
[Unit]
Description=OpenMagic AI web server (FastAPI/uvicorn on 127.0.0.1:$PORT)
After=network.target

[Service]
Type=simple
WorkingDirectory=$WEB_SERVER_DIR
Environment=PYTHONIOENCODING=utf-8
ExecStart=$VENV_PY -m uvicorn server.main:app --host 127.0.0.1 --port $PORT
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
EOF
}

if [[ "$SERVICE_MODE" == "system" ]]; then
    tmp_unit="$(mktemp)"
    unit_body > "$tmp_unit"
    sudo install -m 644 -o root -g root "$tmp_unit" "/etc/systemd/system/$UNIT_NAME" || fail 6 "Could not install $UNIT_NAME to /etc/systemd/system"
    rm -f "$tmp_unit"
    ok "Unit installed: /etc/systemd/system/$UNIT_NAME (runs as $RUN_USER)"

    if ! sudo systemctl daemon-reload; then fail 6 "systemctl daemon-reload failed"; fi
    if ! sudo systemctl enable --now "$UNIT_NAME"; then
        warn "Unit failed to start. Last log lines:"
        sudo journalctl -u "$UNIT_NAME" -n 20 --no-pager || true
        fail 6 "systemctl enable --now $UNIT_NAME failed"
    fi
    ok "Service enabled and started (sudo systemctl status $UNIT_NAME)"
else
    user_unit_dir="$HOME/.config/systemd/user"
    mkdir -p "$user_unit_dir"
    if ! systemctl --user daemon-reload 2>/dev/null; then
        fail 6 "systemd --user instance is not running. Enable systemd in this environment (on WSL: /etc/wsl.conf [boot] systemd=true) or install in system mode (drop --user)."
    fi
    unit_body_user > "$user_unit_dir/$UNIT_NAME"
    ok "Unit installed: $user_unit_dir/$UNIT_NAME"

    if ! systemctl --user enable --now "$UNIT_NAME"; then
        warn "Unit failed to start. Last log lines:"
        journalctl --user -u "$UNIT_NAME" -n 20 --no-pager || true
        fail 6 "systemctl --user enable --now $UNIT_NAME failed"
    fi
    if loginctl enable-linger "$(id -un)" 2>/dev/null; then
        ok "Linger enabled - service survives logout"
    else
        warn "Could not enable linger (needs sudo). Without it the service stops when your last session ends."
    fi
fi

# =============================================================================
# Step 8: smoke test
# =============================================================================
step "Step 8/8: Smoke test against $BASE_URL"

probe_code() {
    # Prints the HTTP status code of $1 (0 if unreachable handled by caller).
    curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$1" || echo "-1"
}

probe_content_type() {
    curl -s -o /dev/null -w '%{content_type}' --max-time 10 "$1" || true
}

ready=false
for i in $(seq 1 30); do
    code="$(probe_code "$BASE_URL/api/health")"
    if [[ "$code" == "200" ]]; then
        ready=true
        ok "Server is ready after $i s"
        break
    fi
    echo "    waiting... ($i/30)"
    sleep 1
done

if [[ "$ready" != "true" ]]; then
    warn "Server did not become ready in 30 s. Last log lines:"
    if [[ "$SERVICE_MODE" == "system" ]]; then
        sudo journalctl -u "$UNIT_NAME" -n 20 --no-pager || true
    else
        journalctl --user -u "$UNIT_NAME" -n 20 --no-pager || true
    fi
    fail 7 "Smoke test: server did not respond on $BASE_URL/api/health within 30 s"
fi

smoke_failures=0

# 1) GET / -> 200 text/html (SPA index from static/)
code="$(probe_code "$BASE_URL/")"
ctype="$(probe_content_type "$BASE_URL/")"
if [[ "$code" == "200" && "$ctype" == text/html* ]]; then
    ok "GET /            -> 200 text/html"
else
    warn "GET /            -> $code $ctype (expected 200 text/html)"
    smoke_failures=$((smoke_failures + 1))
fi

# 2) GET /api/projects without token -> 401 (auth enforced) or 200
#    (APP_TRUST_LOCALHOST=true: loopback clients are trusted, no token needed)
code="$(probe_code "$BASE_URL/api/projects")"
if [[ "$code" == "401" ]]; then
    ok "GET /api/projects -> 401 without token (auth works)"
elif [[ "$code" == "200" ]]; then
    ok "GET /api/projects -> 200 without token (TRUST_LOCALHOST: loopback trusted)"
else
    warn "GET /api/projects -> $code (expected 401 or 200)"
    smoke_failures=$((smoke_failures + 1))
fi

# 3) GET /api/projects with Bearer token -> 200
code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 -H "Authorization: Bearer $api_token" "$BASE_URL/api/projects")"
if [[ "$code" == "200" ]]; then
    ok "GET /api/projects -> 200 with Bearer token"
else
    warn "GET /api/projects -> $code with Bearer token (expected 200)"
    smoke_failures=$((smoke_failures + 1))
fi

# 4) GET /api/health -> 200 (public)
code="$(probe_code "$BASE_URL/api/health")"
if [[ "$code" == "200" ]]; then
    ok "GET /api/health   -> 200 (public)"
else
    warn "GET /api/health   -> $code (expected 200)"
    smoke_failures=$((smoke_failures + 1))
fi

if [[ "$smoke_failures" -gt 0 ]]; then
    warn "Last log lines:"
    if [[ "$SERVICE_MODE" == "system" ]]; then
        sudo journalctl -u "$UNIT_NAME" -n 20 --no-pager || true
    else
        journalctl --user -u "$UNIT_NAME" -n 20 --no-pager || true
    fi
    fail 7 "Smoke test finished with $smoke_failures failed check(s)"
fi

echo
echo "=============================================================="
echo " Installation complete"
echo "=============================================================="
echo " URL:        $BASE_URL"
echo " Token:      $TOKEN_FILE"
if [[ "$SERVICE_MODE" == "system" ]]; then
    echo " Service:    sudo systemctl status $UNIT_NAME"
    echo " Logs:       sudo journalctl -u $UNIT_NAME -f"
else
    echo " Service:    systemctl --user status $UNIT_NAME"
    echo " Logs:       journalctl --user -u $UNIT_NAME -f"
fi
echo
exit 0
