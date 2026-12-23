#!/usr/bin/env bash
# =============================================================================
# OpenMagic AI - macOS full-stack installer (idempotent)
#
# Installs and starts the web stack on macOS:
#   - Python venv for apps/web-server (web-server + backend dependencies,
#     because agent_service.py launches backend run.py / spec_runner.py
#     through the web-server venv's sys.executable)
#   - API token in ~/.openmagic-ai/.token (never overwritten)
#   - apps/web-server/.env (never overwritten)
#   - Production frontend build -> apps/web-server/static (vite outDir)
#   - Autostart via a launchd LaunchAgent (ai.openmagic.web, per-user GUI
#     domain: starts at login, KeepAlive restarts it if it crashes)
#   - Smoke tests against http://127.0.0.1:<port>
#
# Re-running is safe: existing venv/.env/token are kept, the LaunchAgent is
# re-registered (plist overwritten), the frontend is rebuilt.
#
# Usage:  ./scripts/install-macos.sh [--port 3101]
#
# Exit codes (mirror of scripts/install-windows.ps1):
#   0 success
#   1 prerequisite missing/too old (python3 < 3.12, node, npm, curl)
#   2 venv creation or pip install failure
#   3 backend entrypoint import validation failure
#   4 frontend dependency install / build failure
#   5 static output validation failure
#   6 launchd plist / launchctl registration failure
#   7 smoke test failure
#   8 port occupied by a foreign process
# =============================================================================

set -euo pipefail

# Homebrew is not on PATH for non-interactive shells; make sure its binaries
# (python@3.12, node, openssl...) are found regardless of how we are invoked.
export PATH="/opt/homebrew/bin:/usr/local/bin:${PATH:-}"

# --- Paths -------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
WEB_SERVER_DIR="$REPO_ROOT/apps/web-server"
BACKEND_DIR="$REPO_ROOT/apps/backend"
FRONTEND_DIR="$REPO_ROOT/apps/frontend-web"
STATIC_DIR="$WEB_SERVER_DIR/static"
VENV_DIR="$WEB_SERVER_DIR/.venv"
VENV_PYTHON="$VENV_DIR/bin/python"
DATA_DIR="$HOME/.openmagic-ai"
TOKEN_FILE="$DATA_DIR/.token"
SERVER_LOG="$DATA_DIR/web-server.log"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$LAUNCH_AGENTS_DIR/ai.openmagic.web.plist"
LABEL="ai.openmagic.web"
DOMAIN="gui/$UID"
BASE_URL="http://127.0.0.1:${PORT:-3101}"

PORT=3101

# --- Output helpers ----------------------------------------------------------
write_step() { printf '\n==> %s\n' "$1"; }
write_ok()   { printf '    [OK] %s\n' "$1"; }
write_info() { printf '    %s\n' "$1"; }
write_warn() { printf '    [WARN] %s\n' "$1"; }

fail() {
    local code="$1"; shift
    printf '\n[FAIL] %s\n' "$*"
    printf 'Exit code: %s\n' "$code"
    exit "$code"
}

usage() {
    cat <<EOF
Usage: $(basename "$0") [--port N]

Options:
  --port N   Port for the web server (default: 3101)
  -h, --help Show this help

Exit codes: 0 success, 1 prereqs, 2 venv/pip, 3 entrypoint imports,
4 npm ci/build, 5 static output, 6 launchd, 7 smoke, 8 port occupied.
EOF
}

# --- Arguments ----------------------------------------------------------------
while [ $# -gt 0 ]; do
    case "$1" in
        --port)
            shift
            [ $# -gt 0 ] || { printf '[FAIL] --port requires a value\n' >&2; exit 1; }
            PORT="$1"
            ;;
        --port=*)
            PORT="${1#--port=}"
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            printf '[FAIL] Unknown argument: %s\n\n' "$1" >&2
            usage >&2
            exit 1
            ;;
    esac
    shift
done

case "$PORT" in
    ''|*[!0-9]*) fail 1 "Invalid --port value: '$PORT' (expected an integer 1-65535)" ;;
esac
[ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || fail 1 "Port out of range: $PORT (expected 1-65535)"
BASE_URL="http://127.0.0.1:$PORT"

printf '==============================================================\n'
printf ' OpenMagic AI - macOS installer (port %s)\n' "$PORT"
printf ' Repo: %s\n' "$REPO_ROOT"
printf '==============================================================\n'

# =============================================================================
# Step 1/9: prerequisites
# =============================================================================
write_step "Step 1/9: Checking prerequisites (python3 >= 3.12, node, npm, curl)"

command -v python3 >/dev/null 2>&1 || fail 1 "python3 not found in PATH. Install Python 3.12+ with: brew install python@3.12"

PY_VERSION="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
[ -n "$PY_VERSION" ] || fail 1 "python3 -c failed - the python3 command is broken: $(command -v python3)"
# "3.12" sorts before any version >= 3.12; if it is NOT the smallest, we are older.
if [ "$(printf '%s\n' "3.12" "$PY_VERSION" | sort -V | head -n1)" != "3.12" ]; then
    fail 1 "Python $PY_VERSION is too old. OpenMagic AI requires Python >= 3.12 (backend needs it for graphiti/LadybugDB). Install with: brew install python@3.12"
fi
write_ok "Python $PY_VERSION ($(command -v python3))"

command -v node >/dev/null 2>&1 || fail 1 "node not found in PATH. Install Node.js (LTS) with: brew install node"
write_ok "Node $(node --version)"

command -v npm >/dev/null 2>&1 || fail 1 "npm not found in PATH (comes with Node.js). Install with: brew install node"
write_ok "npm $(npm --version)"

command -v curl >/dev/null 2>&1 || fail 1 "curl not found in PATH (ships with macOS; check /usr/bin/curl)"
write_ok "curl present"

command -v openssl >/dev/null 2>&1 || fail 1 "openssl not found in PATH (ships with macOS / Homebrew)"
write_ok "openssl present"

# =============================================================================
# Step 2/9: port availability (idempotent re-run: reclaim our own port)
# =============================================================================
write_step "Step 2/9: Checking port $PORT"

# If a previous install left the LaunchAgent loaded, unload it first -
# otherwise KeepAlive would restart the server while we reclaim the port.
if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
    write_info "LaunchAgent '$LABEL' already loaded - unloading before re-install"
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    sleep 1
fi

# PIDs listening on the port (empty string when free).
port_pids() {
    lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null || true
}

# True when the process was started from our venv python (leftover server).
is_our_process() {
    local pid="$1"
    local cmd
    cmd="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    case "$cmd" in
        "$VENV_DIR"/*) return 0 ;;
        *) return 1 ;;
    esac
}

stop_our_port_holders() {
    local pid cmd
    # shellcheck disable=SC2046  # deliberate word splitting: one PID per line
    for pid in $(port_pids); do
        if is_our_process "$pid"; then
            write_warn "Port $PORT is held by a leftover venv python (PID $pid) - stopping it"
            kill "$pid" 2>/dev/null || true
        else
            cmd="$(ps -p "$pid" -o command= 2>/dev/null || echo '<unknown>')"
            fail 8 "Port $PORT is occupied by a foreign process (PID $pid, $cmd). Free the port and re-run."
        fi
    done
    # Give the OS a moment to release the socket.
    local i
    for i in 1 2 3 4 5; do
        [ -z "$(port_pids)" ] && return 0
        sleep 1
    done
    return 0
}

stop_our_port_holders
if [ -n "$(port_pids)" ]; then
    fail 8 "Port $PORT is still occupied after cleanup."
fi
write_ok "Port $PORT is free"

# =============================================================================
# Step 3/9: venv + dependencies
# =============================================================================
write_step "Step 3/9: Preparing Python venv at $VENV_DIR"

if [ ! -x "$VENV_PYTHON" ]; then
    write_info "Creating venv (first run)..."
    python3 -m venv "$VENV_DIR" || fail 2 "Failed to create venv at $VENV_DIR"
    [ -x "$VENV_PYTHON" ] || fail 2 "venv created but $VENV_PYTHON is missing"
    write_ok "venv created"
else
    write_ok "venv already exists - reusing (idempotent)"
fi

PIP_ARGS=(-m pip install --disable-pip-version-check --no-input)

write_info "Installing web-server requirements (FastAPI, uvicorn, sqlalchemy, ...)"
"$VENV_PYTHON" "${PIP_ARGS[@]}" -r "$WEB_SERVER_DIR/requirements.txt" \
    || fail 2 "pip install of apps/web-server/requirements.txt failed"
write_ok "web-server requirements installed"

# The web-server launches backend scripts (run.py, runners/spec_runner.py)
# through sys.executable == this venv's python (see server/services/
# agent_service.py), so the backend dependency set must live in the SAME venv:
#   python-dotenv, pydantic, jinja2, tree-sitter(+py/js/ts),
#   graphiti-core + real_ladybug (memory), google-generativeai.
# claude-agent-sdk is OPTIONAL in this OpenAI-first fork and intentionally
# skipped (requirements-claude.txt); core/client.py guards its import.
write_info "Installing backend requirements into the same venv (agent_service uses sys.executable)"
"$VENV_PYTHON" "${PIP_ARGS[@]}" -r "$BACKEND_DIR/requirements.txt" \
    || fail 2 "pip install of apps/backend/requirements.txt failed"
write_ok "backend requirements installed"

# PyYAML is imported by backend modules (analysis/ci_discovery.py,
# services/orchestrator.py) but is NOT declared in apps/backend/requirements.txt.
# Install it explicitly so those paths work from this venv.
write_info "Installing pyyaml (undeclared backend import: analysis/ci_discovery, services/orchestrator)"
"$VENV_PYTHON" "${PIP_ARGS[@]}" "pyyaml>=6.0" \
    || fail 2 "pip install pyyaml failed"
write_ok "pyyaml installed"

# =============================================================================
# Step 4/9: validate backend entrypoints import cleanly with the venv python
# =============================================================================
write_step "Step 4/9: Validating backend entrypoints (run.py, spec_runner.py --help)"

for entry in "$BACKEND_DIR/run.py" "$BACKEND_DIR/runners/spec_runner.py"; do
    if ! "$VENV_PYTHON" "$entry" --help >/dev/null 2>&1; then
        # Re-run showing output so the missing dependency is visible.
        "$VENV_PYTHON" "$entry" --help || true
        fail 3 "Backend entrypoint '$entry' failed to start with the venv python. Check missing dependencies above."
    fi
    write_ok "$(basename "$entry") imports OK"
done

# =============================================================================
# Step 5/9: API token (~/.openmagic-ai/.token - never overwrite)
# =============================================================================
write_step "Step 5/9: API token ($TOKEN_FILE)"

if [ ! -d "$DATA_DIR" ]; then
    mkdir -p "$DATA_DIR"
    write_info "Created data directory $DATA_DIR"
fi

if [ -f "$TOKEN_FILE" ]; then
    api_token="$(tr -d '[:space:]' < "$TOKEN_FILE")"
    write_ok "Token already exists - keeping it (prefix: ${api_token:0:6}...)"
else
    # 32 random bytes -> base64url (no padding), same alphabet as the
    # Windows installer (CSPRNG + ToBase64String + '-'/'_' substitution).
    api_token="$(openssl rand 32 | base64 | tr '+/' '-_' | tr -d '\n=')"
    printf '%s' "$api_token" > "$TOKEN_FILE"
    chmod 600 "$TOKEN_FILE"
    write_ok "Generated new token -> $TOKEN_FILE (prefix: ${api_token:0:6}...)"
fi

# =============================================================================
# Step 6/9: apps/web-server/.env (never overwrite)
# =============================================================================
write_step "Step 6/9: Web-server .env ($WEB_SERVER_DIR/.env)"

ENV_FILE="$WEB_SERVER_DIR/.env"
if [ -f "$ENV_FILE" ]; then
    write_ok ".env already exists - keeping it"
    env_port_line="$(grep -E '^[[:space:]]*APP_PORT[[:space:]]*=' "$ENV_FILE" | head -n1 || true)"
    if [ -n "$env_port_line" ]; then
        env_port_value="$(printf '%s' "$env_port_line" | sed -E 's/^[^=]*=[[:space:]]*//' | tr -d '[:space:]')"
        if [ "$env_port_value" != "$PORT" ]; then
            write_warn ".env sets APP_PORT=$env_port_value but installer port is $PORT - the LaunchAgent uses --port $PORT explicitly"
        fi
    fi
else
    cat > "$ENV_FILE" <<EOF
# OpenMagic AI Web Server configuration
# Generated by scripts/install-macos.sh (safe to edit; installer won't overwrite)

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
    write_ok ".env created (APP_HOST=127.0.0.1, APP_PORT=$PORT, APP_DEBUG=false)"
fi

# =============================================================================
# Step 7/9: frontend production build -> apps/web-server/static
# =============================================================================
write_step "Step 7/9: Building frontend (npm workspaces) -> $STATIC_DIR"

# This repo is an npm workspaces monorepo: the lockfile (package-lock.json,
# tracked in git) and hoisted node_modules live at the REPO ROOT, so npm ci
# must run from the root; the build then runs in apps/frontend-web.
cd "$REPO_ROOT"
if [ -f "$REPO_ROOT/package-lock.json" ]; then
    write_info "Root package-lock.json found - npm ci (workspaces)"
    npm ci --no-audit --no-fund || fail 4 "npm ci failed"
else
    write_info "No root package-lock.json - npm install (workspaces)"
    npm install --no-audit --no-fund || fail 4 "npm install failed"
fi
write_ok "npm dependencies ready"

write_info "Running production build (tsc && vite build)..."
# vite.config.ts: build.outDir = ../web-server/static, emptyOutDir = true,
# base defaults to '/' which matches the StaticFiles mount at '/' in server/main.py.
(cd "$FRONTEND_DIR" && npm run build) || fail 4 "Frontend build failed"

# Validate build output
INDEX_HTML="$STATIC_DIR/index.html"
[ -f "$INDEX_HTML" ] || fail 5 "Build finished but $INDEX_HTML is missing"
ASSET_DIR="$STATIC_DIR/assets"
[ -d "$ASSET_DIR" ] || fail 5 "Build finished but $ASSET_DIR is missing"
asset_count="$(find "$ASSET_DIR" -type f | wc -l | tr -d '[:space:]')"
if ! grep -qE '"/assets/|'"'"'/assets/|\./assets/' "$INDEX_HTML"; then
    fail 5 "index.html does not reference /assets/ - vite base path may be wrong for the '/' mount"
fi
write_ok "static/ validated: index.html + $asset_count asset files (base path '/')"

# =============================================================================
# Step 8/9: autostart (launchd LaunchAgent, per-user GUI domain)
# =============================================================================
write_step "Step 8/9: Registering LaunchAgent ($LABEL)"

mkdir -p "$LAUNCH_AGENTS_DIR"

# The plist is overwritten on every run (unlike .env/token) so port and paths
# always match the current invocation.
cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$VENV_PYTHON</string>
        <string>-m</string>
        <string>uvicorn</string>
        <string>server.main:app</string>
        <string>--host</string>
        <string>127.0.0.1</string>
        <string>--port</string>
        <string>$PORT</string>
    </array>
    <key>WorkingDirectory</key>
    <string>$WEB_SERVER_DIR</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>$SERVER_LOG</string>
    <key>StandardErrorPath</key>
    <string>$SERVER_LOG</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PYTHONIOENCODING</key>
        <string>utf-8</string>
    </dict>
</dict>
</plist>
EOF
write_ok "LaunchAgent written: $PLIST_PATH (log: $SERVER_LOG)"

# Sanity-check the plist before loading it.
if command -v plutil >/dev/null 2>&1; then
    plutil -lint "$PLIST_PATH" >/dev/null 2>&1 || fail 6 "plist validation failed: $PLIST_PATH"
fi

# Load (re)loading is idempotent: bootout first, ignoring "not loaded" errors.
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
sleep 1  # let the old process exit before kickstarting a new one
launchctl bootstrap "$DOMAIN" "$PLIST_PATH" \
    || fail 6 "launchctl bootstrap $DOMAIN $PLIST_PATH failed"
launchctl kickstart -k "$DOMAIN/$LABEL" \
    || fail 6 "launchctl kickstart -k $DOMAIN/$LABEL failed"
write_ok "LaunchAgent $LABEL loaded (RunAtLoad + KeepAlive)"

# =============================================================================
# Step 9/9: smoke test
# =============================================================================
write_step "Step 9/9: Smoke test against $BASE_URL"

# http_code URL [curl-args...] -> prints "<code> <content-type>"
http_probe() {
    local url="$1"; shift
    curl -s -o /dev/null --max-time 10 -w '%{http_code} %{content_type}' "$@" "$url" 2>/dev/null || printf '000 '
}

write_info "Waiting for server to come up..."
ready=false
for i in $(seq 1 30); do
    sleep 1
    code="$(http_probe "$BASE_URL/api/health" | awk '{print $1}')"
    if [ "$code" = "200" ]; then
        ready=true
        write_ok "Server is ready after $i s"
        break
    fi
    printf '    waiting... (%s/30)\n' "$i"
done

if [ "$ready" != "true" ]; then
    write_warn "Server did not become ready in 30 s. Last log lines:"
    [ -f "$SERVER_LOG" ] && tail -n 20 "$SERVER_LOG" || true
    fail 7 "Smoke test: server did not respond on $BASE_URL/api/health within 30 s"
fi

smoke_failures=0

# 1) GET / -> 200 text/html (SPA index from static/)
probe_out="$(http_probe "$BASE_URL/")"
root_code="${probe_out%% *}"
root_ct="${probe_out#* }"
root_html=false
case "$root_ct" in *text/html*) root_html=true ;; esac
if [ "$root_code" = "200" ] && [ "$root_html" = "true" ]; then
    write_ok "GET /            -> 200 text/html"
else
    write_warn "GET /            -> $root_code $root_ct (expected 200 text/html)"
    smoke_failures=$((smoke_failures + 1))
fi

# 2) GET /api/projects without token -> 401 (auth enforced) or 200
#    (APP_TRUST_LOCALHOST=true: loopback clients are trusted, no token needed)
code="$(http_probe "$BASE_URL/api/projects" | awk '{print $1}')"
if [ "$code" = "401" ]; then
    write_ok "GET /api/projects -> 401 without token (auth works)"
elif [ "$code" = "200" ]; then
    write_ok "GET /api/projects -> 200 without token (TRUST_LOCALHOST: loopback trusted)"
else
    write_warn "GET /api/projects -> $code (expected 401 or 200)"
    smoke_failures=$((smoke_failures + 1))
fi

# 3) GET /api/projects with Bearer token -> 200
code="$(http_probe "$BASE_URL/api/projects" -H "Authorization: Bearer $api_token" | awk '{print $1}')"
if [ "$code" = "200" ]; then
    write_ok "GET /api/projects -> 200 with Bearer token"
else
    write_warn "GET /api/projects -> $code with Bearer token (expected 200)"
    smoke_failures=$((smoke_failures + 1))
fi

# 4) GET /api/health -> 200 (public)
code="$(http_probe "$BASE_URL/api/health" | awk '{print $1}')"
if [ "$code" = "200" ]; then
    write_ok "GET /api/health   -> 200 (public)"
else
    write_warn "GET /api/health   -> $code (expected 200)"
    smoke_failures=$((smoke_failures + 1))
fi

if [ "$smoke_failures" -gt 0 ]; then
    write_warn "Last log lines:"
    [ -f "$SERVER_LOG" ] && tail -n 20 "$SERVER_LOG" || true
    fail 7 "Smoke test finished with $smoke_failures failed check(s)"
fi

printf '\n==============================================================\n'
printf ' Installation complete\n'
printf '==============================================================\n'
printf ' URL:        %s\n' "$BASE_URL"
printf ' Token:      %s\n' "$TOKEN_FILE"
printf ' Server log: %s\n' "$SERVER_LOG"
printf ' Autostart:  launchd LaunchAgent %s\n' "$LABEL"
printf '              status: launchctl print %s/%s\n' "$DOMAIN" "$LABEL"
printf '\n'
exit 0