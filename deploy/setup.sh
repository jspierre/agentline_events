#!/usr/bin/env bash
# Guided setup for an installed gateway: names, email, admin login, AgentLine agent and phone number,
# webhook, phone greeting, then what to do in ChatGPT. Safe to run again: finished steps are skipped,
# so after a pause (for example to add money at AgentLine) it carries on where it stopped.
# install.sh runs it at the end of a guided install.
# Usage: sudo deploy/setup.sh [--instance NAME]
set -euo pipefail
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
INSTANCE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --instance) INSTANCE="$2"; shift 2 ;;
    -h|--help) sed -n '2,7p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ $EUID -eq 0 ]] || { echo "run as root (sudo deploy/setup.sh)" >&2; exit 1; }
if [[ -z "$INSTANCE" ]]; then  # the instance whose manifest names this folder
  INSTANCE="$(grep -lxF "app_dir=$APP_DIR" /var/lib/*/install-manifest.txt 2>/dev/null | head -1 | cut -d/ -f4 || true)"
fi
[[ -n "$INSTANCE" && -f "/etc/$INSTANCE/bridge.env" ]] || { echo "no installed gateway found here; run deploy/install.sh first (or give --instance)" >&2; exit 1; }
[[ -t 0 ]] || { echo "the setup asks questions: run it in a terminal" >&2; exit 1; }
cd "$APP_DIR"
exec "/opt/$INSTANCE/venv/bin/python" -m agentline_bridge --env-file "/etc/$INSTANCE/bridge.env" setup --instance "$INSTANCE"
