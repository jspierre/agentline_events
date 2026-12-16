#!/usr/bin/env bash
# Manage admin panel users as the service user, with the installed venv and config.
# Usage: sudo deploy/admin.sh [--instance NAME] create|reset-totp|set-password|disable|enable|list [username] | rename OLD NEW | set-email NAME ADDRESS
set -euo pipefail
INSTANCE=dante-gateway
if [[ "${1:-}" == "--instance" ]]; then INSTANCE="$2"; shift 2; fi
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$APP_DIR"
exec sudo -u "$INSTANCE" env BRIDGE_ENV_FILE="/etc/$INSTANCE/bridge.env" \
  "/opt/$INSTANCE/venv/bin/python" -m agentline_bridge admin "$@"
