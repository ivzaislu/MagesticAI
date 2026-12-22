#!/usr/bin/env bash
# =============================================================================
# OpenMagic AI - macOS uninstaller (symmetric to install-macos.sh)
#
# Stops and removes the launchd LaunchAgent (ai.openmagic.web) and kills a
# still-running server started from apps/web-server/.venv.
#
# By default it does NOT touch: the venv, the frontend build (static/),
# apps/web-server/.env and the API token / data dir (~/.openmagic-ai).
# Use the flags below for optional cleanup.
#
# Usage:
#   ./scripts/uninstall-macos.sh [--port 3101]
#       [--remove-venv] [--remove-static] [--remove-env] [--remove-data]
#
# Exit codes: 0 success, 1 cleanup failure (or bad arguments)
# =============================================================================

set -euo pipefail

# Homebrew is not on PATH for non-interactive shells.
export PATH="/opt/homebrew/bin:/usr/local/bin:${PATH:-}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
WEB_SERVER_DIR="$REPO_ROOT/apps/web-server"
VENV_DIR="$WEB_SERVER_DIR/.venv"
STATIC_DIR="$WEB_SERVER_DIR/static"
ENV_FILE="$WEB_SERVER_DIR/.env"
DATA_DIR="$HOME/.openmagic-ai"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$LAUNCH_AGENTS_DIR/ai.openmagic.web.plist"
LABEL="ai.openmagic.web"
DOMAIN="gui/$UID"

PORT=3101
REMOVE_VENV=false
REMOVE_STATIC=false
REMOVE_ENV=false
REMOVE_DATA=false

# --- Output helpers ----------------------------------------------------------
write_step() { printf '\n==> %s\n' "$1"; }
write_ok()   { printf '    [OK] %s\n' "$1"; }
write_info() { printf '    %s\n' "$1"; }
write_warn() { printf '    [WARN] %s\n' "$1"; }

fail() {
    printf '\n[FAIL] %s\n' "$*"
    printf 'Exit code: 1\n'
    exit 1
}

usage() {
    cat <<EOF
Usage: $(basename "$0") [--port N] [--remove-venv] [--remove-static]
                        [--remove-env] [--remove-data]

Options:
  --port N         Port the server listens on (default: 3101; used to find
                   a leftover process - only ours, from the venv, is killed)
  --remove-venv    Delete apps/web-server/.venv
  --remove-static  Delete apps/web-server/static (frontend build)
  --remove-env     Delete apps/web-server/.env
  --remove-data    Delete ~/.openmagic-ai (API token, logs, web UI data!)
  -h, --help       Show this help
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
        --remove-venv)   REMOVE_VENV=true ;;
        --remove-static) REMOVE_STATIC=true ;;
        --remove-env)    REMOVE_ENV=true ;;
        --remove-data)   REMOVE_DATA=true ;;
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
    ''|*[!0-9]*) fail "Invalid --port value: '$PORT' (expected an integer 1-65535)" ;;
esac

printf '==============================================================\n'
printf ' OpenMagic AI - macOS uninstaller\n'
printf '==============================================================\n'

# --- 1. Stop and remove the LaunchAgent ---------------------------------------
write_step "Removing LaunchAgent ($LABEL)"

if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
    if launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null; then
        write_ok "LaunchAgent '$LABEL' stopped and unloaded"
    else
        write_warn "launchctl bootout $DOMAIN/$LABEL failed - removing the plist anyway"
    fi
else
    write_info "LaunchAgent '$LABEL' not loaded - nothing to stop"
fi

if [ -f "$PLIST_PATH" ]; then
    if rm -f "$PLIST_PATH"; then
        write_ok "Removed $PLIST_PATH"
    else
        fail "Failed to remove $PLIST_PATH"
    fi
else
    write_info "Plist not found - nothing to remove"
fi

# --- 2. Kill leftover server process (only ours: venv python on the port) ----
write_step "Checking for a running server process (port $PORT)"

# True when the process was started from our venv python.
is_our_process() {
    local pid="$1"
    local cmd
    cmd="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    case "$cmd" in
        "$VENV_DIR"/*) return 0 ;;
        *) return 1 ;;
    esac
}

killed=false
# shellcheck disable=SC2046  # deliberate word splitting: one PID per line
for pid in $(lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null || true); do
    if is_our_process "$pid"; then
        cmd="$(ps -p "$pid" -o command= 2>/dev/null || echo '<unknown>')"
        write_info "Stopping server process PID $pid ($cmd)"
        kill "$pid" 2>/dev/null || true
        killed=true
    else
        write_info "PID $pid on port $PORT is not from our venv - leaving it alone"
    fi
done

if [ "$killed" = "true" ]; then
    sleep 1
    write_ok "Leftover server process stopped"
else
    write_ok "No server process from $VENV_DIR is running"
fi

# --- 3. Optional cleanup -------------------------------------------------------
write_step "Optional cleanup"

if [ "$REMOVE_VENV" = "true" ]; then
    if [ -d "$VENV_DIR" ]; then
        rm -rf "$VENV_DIR" || fail "Failed to remove venv: $VENV_DIR"
        write_ok "Removed venv: $VENV_DIR"
    else
        write_info "venv not present"
    fi
else
    write_info "venv kept (use --remove-venv to delete)"
fi

if [ "$REMOVE_STATIC" = "true" ]; then
    if [ -d "$STATIC_DIR" ]; then
        rm -rf "$STATIC_DIR" || fail "Failed to remove $STATIC_DIR"
        write_ok "Removed static build: $STATIC_DIR"
    else
        write_info "static/ not present"
    fi
else
    write_info "static/ kept (use --remove-static to delete)"
fi

if [ "$REMOVE_ENV" = "true" ]; then
    if [ -f "$ENV_FILE" ]; then
        rm -f "$ENV_FILE" || fail "Failed to remove $ENV_FILE"
        write_ok "Removed $ENV_FILE"
    else
        write_info ".env not present"
    fi
else
    write_info ".env kept (use --remove-env to delete)"
fi

if [ "$REMOVE_DATA" = "true" ]; then
    write_warn "Removing $DATA_DIR - this deletes the API token, the server log and web UI data!"
    if [ -d "$DATA_DIR" ]; then
        rm -rf "$DATA_DIR" || fail "Failed to remove $DATA_DIR"
        write_ok "Removed data dir: $DATA_DIR"
    else
        write_info "data dir not present"
    fi
else
    write_info "data dir kept (use --remove-data to delete; it contains the API token)"
fi

printf '\n'
write_ok "Uninstall complete"
exit 0