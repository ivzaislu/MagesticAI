#!/usr/bin/env bash
# =============================================================================
# OpenMagic AI - Linux uninstaller (symmetric to install-linux.sh)
#
# Stops and removes the systemd autostart unit (openmagic-web.service,
# system-level by default or user-level) and kills a still-running server
# started from apps/web-server/.venv.
#
# By default it does NOT touch: the venv, the frontend build (static/),
# apps/web-server/.env and the API token / data dir (~/.openmagic-ai).
# Use the flags below for optional cleanup.
#
# Usage:
#   ./scripts/uninstall-linux.sh [--port 3101] [--user]
#       [--remove-venv] [--remove-static] [--remove-env] [--remove-data]
#
# Exit codes: 0 success, 1 cleanup failure
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
WEB_SERVER_DIR="$REPO_ROOT/apps/web-server"
VENV_DIR="$WEB_SERVER_DIR/.venv"
STATIC_DIR="$WEB_SERVER_DIR/static"
ENV_FILE="$WEB_SERVER_DIR/.env"
DATA_DIR="$HOME/.openmagic-ai"
UNIT_NAME="openmagic-web.service"
SERVICE_MODE="system"
PORT=3101

REMOVE_VENV=false
REMOVE_STATIC=false
REMOVE_ENV=false
REMOVE_DATA=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --port)          PORT="${2:?--port requires a value}"; shift 2 ;;
        --port=*)        PORT="${1#*=}"; shift ;;
        --user)          SERVICE_MODE="user"; shift ;;
        --remove-venv)   REMOVE_VENV=true; shift ;;
        --remove-static) REMOVE_STATIC=true; shift ;;
        --remove-env)    REMOVE_ENV=true; shift ;;
        --remove-data)   REMOVE_DATA=true; shift ;;
        -h|--help)
            grep '^#' "$0" | head -20
            exit 0
            ;;
        *)
            echo "[FAIL] Unknown argument: $1 (try --help)" >&2
            exit 1
            ;;
    esac
done

function step() { echo; echo "==> $*"; }
function ok()   { echo "    [OK] $*"; }
function info() { echo "    $*"; }
function warn() { echo "    [WARN] $*"; }

echo "=============================================================="
echo " OpenMagic AI - Linux uninstaller"
echo "=============================================================="

# --- 1. Stop and remove autostart --------------------------------------------
step "Removing autostart"

if [[ "$SERVICE_MODE" == "system" ]]; then
    if systemctl list-unit-files "$UNIT_NAME" --no-legend 2>/dev/null | grep -q .; then
        sudo systemctl disable --now "$UNIT_NAME" 2>/dev/null || true
        if sudo rm -f "/etc/systemd/system/$UNIT_NAME"; then
            ok "System unit stopped, disabled and removed: /etc/systemd/system/$UNIT_NAME"
            sudo systemctl daemon-reload
        else
            warn "Failed to remove /etc/systemd/system/$UNIT_NAME"
        fi
    else
        info "System unit '$UNIT_NAME' not found - nothing to do"
    fi
else
    if systemctl --user list-unit-files "$UNIT_NAME" --no-legend 2>/dev/null | grep -q .; then
        systemctl --user disable --now "$UNIT_NAME" 2>/dev/null || true
        rm -f "$HOME/.config/systemd/user/$UNIT_NAME" && ok "User unit stopped and removed" || warn "Failed to remove user unit"
        systemctl --user daemon-reload 2>/dev/null || true
    else
        info "User unit '$UNIT_NAME' not found - nothing to do"
    fi
fi

# --- 2. Kill leftover server process (only ours: our venv python) ------------
step "Checking for a running server process"

killed=false
pids="$(ss -ltnp "sport = :$PORT" 2>/dev/null | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u || true)"
for pid in $pids; do
    cmdline="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)"
    if [[ "$cmdline" == *"$VENV_DIR"* ]]; then
        info "Stopping server process PID $pid ($cmdline)"
        kill "$pid" 2>/dev/null || true
        killed=true
    fi
done
if [[ "$killed" != "true" ]]; then
    ok "No server process from $VENV_DIR is running"
fi

# --- 3. Optional cleanup ------------------------------------------------------
step "Optional cleanup"

if $REMOVE_VENV; then
    if [[ -d "$VENV_DIR" ]]; then
        rm -rf "$VENV_DIR"
        ok "Removed venv: $VENV_DIR"
    else
        info "venv not present"
    fi
else
    info "venv kept (use --remove-venv to delete)"
fi

if $REMOVE_STATIC; then
    if [[ -d "$STATIC_DIR" ]]; then
        rm -rf "$STATIC_DIR"
        ok "Removed static build: $STATIC_DIR"
    else
        info "static/ not present"
    fi
else
    info "static/ kept (use --remove-static to delete)"
fi

if $REMOVE_ENV; then
    if [[ -f "$ENV_FILE" ]]; then
        rm -f "$ENV_FILE"
        ok "Removed $ENV_FILE"
    else
        info ".env not present"
    fi
else
    info ".env kept (use --remove-env to delete)"
fi

if $REMOVE_DATA; then
    warn "Removing $DATA_DIR (API token, server log, web UI data)!"
    if [[ -d "$DATA_DIR" ]]; then
        rm -rf "$DATA_DIR"
        ok "Removed data dir: $DATA_DIR"
    else
        info "data dir not present"
    fi
else
    info "data dir kept (use --remove-data to delete; it contains the API token)"
fi

echo
ok "Uninstall complete"
exit 0
