#!/usr/bin/env bash
# Install the AgentLine MCP Events bridge on this server.
#
# Usage: sudo deploy/install.sh [--instance NAME] [--port PORT] [--apache]
#
#   --instance NAME  system user, unit and directory name (default agentline-bridge)
#   --port PORT      loopback port (default 8791)
#   --apache         also enable mod_proxy_http and switch the site's .htaccess
#                    to proxy to the bridge (changes the live web server)
#
# Everything created outside the app folder is recorded in
# /var/lib/NAME/install-manifest.txt, which deploy/uninstall.sh reads.
set -euo pipefail

INSTANCE=agentline-bridge
PORT=8791
APACHE=0
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --instance) INSTANCE="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --apache) APACHE=1; shift ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
[[ "$INSTANCE" =~ ^[a-z][a-z0-9-]{2,31}$ ]] || { echo "bad instance name" >&2; exit 2; }
[[ "$PORT" =~ ^[0-9]+$ ]] || { echo "bad port" >&2; exit 2; }

ETC_DIR="/etc/$INSTANCE"
STATE_DIR="/var/lib/$INSTANCE"
UNIT="/etc/systemd/system/$INSTANCE.service"
MANIFEST="$STATE_DIR/install-manifest.txt"

python3 -c 'import sys; assert sys.version_info >= (3, 10), "Python 3.10+ required"'
command -v sqlite3 >/dev/null || echo "note: sqlite3 CLI not found (optional, used for backups)"

record() { grep -qxF "$1" "$MANIFEST" 2>/dev/null || echo "$1" >> "$MANIFEST"; }

# 1. System user (no login, no home)
if ! id "$INSTANCE" >/dev/null 2>&1; then
  useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$INSTANCE"
  CREATED_USER=1
else
  CREATED_USER=0
fi

# 2. State directory and manifest
install -d -m 0700 -o "$INSTANCE" -g "$INSTANCE" "$STATE_DIR"
touch "$MANIFEST"; chmod 0600 "$MANIFEST"
record "app_dir=$APP_DIR"
record "instance=$INSTANCE"
record "port=$PORT"
[[ $CREATED_USER -eq 1 ]] && record "user=$INSTANCE"
record "dir=$STATE_DIR"

# 3. Configuration (kept if it already exists)
install -d -m 0750 -o root -g "$INSTANCE" "$ETC_DIR"
record "dir=$ETC_DIR"
if [[ ! -f "$ETC_DIR/bridge.env" ]]; then
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  sed -e "s|^BRIDGE_MCP_PATH_TOKEN=.*|BRIDGE_MCP_PATH_TOKEN=$TOKEN|" \
      -e "s|^BRIDGE_BIND_PORT=.*|BRIDGE_BIND_PORT=$PORT|" \
      -e "s|^BRIDGE_DB_PATH=.*|BRIDGE_DB_PATH=$STATE_DIR/bridge.db|" \
      "$APP_DIR/deploy/bridge.env.example" > "$ETC_DIR/bridge.env"
  echo "created $ETC_DIR/bridge.env with a new MCP path token"
fi
chown root:"$INSTANCE" "$ETC_DIR/bridge.env"; chmod 0640 "$ETC_DIR/bridge.env"

# 4. App code must be readable by the service user
chmod -R o+rX "$APP_DIR/agentline_bridge"

# 5. Database
sudo -u "$INSTANCE" env BRIDGE_ENV_FILE="$ETC_DIR/bridge.env" \
  bash -c "cd '$APP_DIR' && python3 -m agentline_bridge init-db"

# 6. systemd unit
sed -e "s|@INSTANCE@|$INSTANCE|g" -e "s|@APP_DIR@|$APP_DIR|g" \
  "$APP_DIR/deploy/agentline-bridge.service" > "$UNIT"
chmod 0644 "$UNIT"
record "systemd=$UNIT"
systemctl daemon-reload
systemctl enable --now "$INSTANCE.service"
sleep 2
if curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null; then
  echo "service $INSTANCE is up on 127.0.0.1:$PORT"
else
  echo "WARNING: health check failed; see: journalctl -u $INSTANCE -n 50" >&2
fi

# 7. Optional: Apache proxy (live web server change)
if [[ $APACHE -eq 1 ]]; then
  if ! apache2ctl -M 2>/dev/null | grep -q proxy_http_module; then
    a2enmod -q proxy proxy_http
    record "apache_mod_enabled=proxy_http"
  fi
  [[ -f "$APP_DIR/.htaccess" ]] && cp -p "$APP_DIR/.htaccess" "$STATE_DIR/htaccess.before-install"
  sed -e "s|@PORT@|$PORT|g" "$APP_DIR/deploy/htaccess.proxy" > "$APP_DIR/.htaccess"
  chown www-data:www-data "$APP_DIR/.htaccess"; chmod 0644 "$APP_DIR/.htaccess"
  record "htaccess=$APP_DIR/.htaccess"
  apache2ctl configtest && systemctl reload apache2
  echo "Apache now proxies this site to 127.0.0.1:$PORT"
fi

echo
echo "Installed. Manifest: $MANIFEST"
echo "MCP URL: <BRIDGE_PUBLIC_BASE_URL>/mcp/<BRIDGE_MCP_PATH_TOKEN>, both in $ETC_DIR/bridge.env"
echo "Print it with: sudo deploy/show-mcp-url.sh${INSTANCE:+ --instance $INSTANCE}"
