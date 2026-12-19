#!/usr/bin/env bash
# Upgrade an installed gateway to the latest code: backup, git pull, dependencies, restart, health check.
# The database migrates itself when the web service starts. The site's .htaccess (written by install.sh,
# not part of the repository) is kept as it is.
# Usage: sudo deploy/upgrade.sh [--instance NAME]
set -euo pipefail
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
INSTANCE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --instance) INSTANCE="$2"; shift 2 ;;
    -h|--help) sed -n '2,5p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ $EUID -eq 0 ]] || { echo "run as root (sudo deploy/upgrade.sh)" >&2; exit 1; }
if [[ -z "$INSTANCE" ]]; then
  INSTANCE="$(grep -lxF "app_dir=$APP_DIR" /var/lib/*/install-manifest.txt 2>/dev/null | head -1 | cut -d/ -f4 || true)"
fi
ENVF="/etc/$INSTANCE/bridge.env"
[[ -n "$INSTANCE" && -f "$ENVF" ]] || { echo "no installed gateway found here (give --instance)" >&2; exit 1; }
OWNER="$(stat -c %U "$APP_DIR/.git")"
PORT="$(grep -E '^BRIDGE_BIND_PORT=' "$ENVF" | cut -d= -f2-)"
app() { sudo -u "$INSTANCE" env BRIDGE_ENV_FILE="$ENVF" bash -c "cd '$APP_DIR' && '/opt/$INSTANCE/venv/bin/python' -m agentline_bridge $*"; }

echo "1. backup"
app backup
echo "2. code"
KEEP=""
if [[ -f "$APP_DIR/.htaccess" ]]; then KEEP="$(mktemp)"; cp -p "$APP_DIR/.htaccess" "$KEEP"; fi
BEFORE="$(sudo -u "$OWNER" git -C "$APP_DIR" rev-parse --short HEAD)"
sudo -u "$OWNER" git -C "$APP_DIR" fetch -q origin || { echo "git fetch failed; nothing was changed" >&2; exit 1; }
# Older checkouts tracked .htaccess (or hid local changes with skip-worktree): let git replace it and put ours
# straight back (fetched first, so this takes a moment).
sudo -u "$OWNER" git -C "$APP_DIR" update-index --no-skip-worktree .htaccess 2>/dev/null || true
sudo -u "$OWNER" git -C "$APP_DIR" checkout -- .htaccess 2>/dev/null || true
if ! sudo -u "$OWNER" git -C "$APP_DIR" merge -q --ff-only "@{upstream}"; then
  [[ -n "$KEEP" ]] && cp -p "$KEEP" "$APP_DIR/.htaccess" && rm -f "$KEEP"
  echo "git merge failed (local changes?); nothing was changed" >&2; exit 1
fi
if [[ -n "$KEEP" ]]; then cp -p "$KEEP" "$APP_DIR/.htaccess"; rm -f "$KEEP"; fi
AFTER="$(sudo -u "$OWNER" git -C "$APP_DIR" rev-parse --short HEAD)"
echo "   $BEFORE -> $AFTER"
echo "3. dependencies"
"/opt/$INSTANCE/venv/bin/pip" install -q --disable-pip-version-check -r "$APP_DIR/requirements.txt"
chmod -R a+rX "/opt/$INSTANCE/venv" "$APP_DIR/agentline_bridge"
echo "4. restart"
systemctl restart "$INSTANCE-web" "$INSTANCE-worker"
for _ in $(seq 1 30); do
  sleep 1
  if curl -fsS "http://127.0.0.1:$PORT/ready" >/dev/null 2>&1; then
    echo "upgraded $INSTANCE to $AFTER; it is up on 127.0.0.1:$PORT"; exit 0
  fi
done
echo "WARNING: $INSTANCE isn't ready; see journalctl -u $INSTANCE-web -u $INSTANCE-worker" >&2
exit 1
