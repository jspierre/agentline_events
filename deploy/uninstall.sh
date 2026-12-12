#!/usr/bin/env bash
# Remove everything deploy/install.sh (or the app later) put outside the app folder.
#
# Usage: sudo deploy/uninstall.sh [--instance NAME] [--yes] [--backup-dir DIR] [--no-backup]
#
#   --yes          do not prompt (still makes a backup unless --no-backup)
#   --backup-dir   where to write the final backup (default /root)
#   --no-backup    skip the final database/config backup
set -euo pipefail

INSTANCE=agentline-bridge
ASSUME_YES=0
BACKUP=1
BACKUP_DIR=/root

while [[ $# -gt 0 ]]; do
  case "$1" in
    --instance) INSTANCE="$2"; shift 2 ;;
    --yes) ASSUME_YES=1; shift ;;
    --backup-dir) BACKUP_DIR="$2"; shift 2 ;;
    --no-backup) BACKUP=0; shift ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
[[ "$INSTANCE" =~ ^[a-z][a-z0-9-]{2,31}$ ]] || { echo "bad instance name" >&2; exit 2; }

ETC_DIR="/etc/$INSTANCE"
STATE_DIR="/var/lib/$INSTANCE"
UNIT="/etc/systemd/system/$INSTANCE.service"
MANIFEST="$STATE_DIR/install-manifest.txt"
REMOVED=()

confirm() {
  [[ $ASSUME_YES -eq 1 ]] && return 0
  read -r -p "$1 [y/N] " a; [[ "$a" =~ ^[Yy] ]]
}
mget() { grep -E "^$1=" "$MANIFEST" 2>/dev/null | cut -d= -f2- || true; }

echo "Uninstalling $INSTANCE"
[[ -f "$MANIFEST" ]] || echo "note: no manifest at $MANIFEST; removing default locations"
APP_DIR="$(mget app_dir | head -1)"
HT="$(mget htaccess | head -1)"
MOD_ENABLED="$(mget apache_mod_enabled)"
CREATED_USER="$(mget user)"

# 1. Final backup (database and config) before anything is removed
if [[ $BACKUP -eq 1 && ( -d "$STATE_DIR" || -d "$ETC_DIR" ) ]]; then
  if [[ $ASSUME_YES -eq 1 ]] || confirm "Write a final backup to $BACKUP_DIR first?"; then
    TS="$(date +%Y%m%d-%H%M%S)"
    OUT="$BACKUP_DIR/$INSTANCE-final-$TS.tar.gz"
    TMP="$(mktemp -d)"
    if [[ -f "$STATE_DIR/bridge.db" ]]; then
      if command -v sqlite3 >/dev/null; then
        sqlite3 "$STATE_DIR/bridge.db" ".backup '$TMP/bridge.db'"
      else
        cp -p "$STATE_DIR/bridge.db" "$TMP/"
      fi
    fi
    [[ -f "$ETC_DIR/bridge.env" ]] && cp -p "$ETC_DIR/bridge.env" "$TMP/"
    cp -p "$STATE_DIR"/agent-settings-before-*.json "$TMP/" 2>/dev/null || true
    (umask 077; tar -C "$TMP" -czf "$OUT" .)
    rm -rf "$TMP"
    echo "backup written: $OUT (contains secrets; mode 0600)"
  fi
fi

# 2. AgentLine webhook (remote): remove it while the API key is still available
ENVF="$ETC_DIR/bridge.env"
if [[ -f "$ENVF" ]] && grep -qE '^BRIDGE_AGENTLINE_WEBHOOK_ENABLED=(true|1|yes)' "$ENVF" \
     && grep -qE '^BRIDGE_AGENTLINE_API_KEY=.+' "$ENVF" && [[ -n "$APP_DIR" ]]; then
  if confirm "Delete Dante's AgentLine webhook (it points at this bridge)?"; then
    if (cd "$APP_DIR" && python3 -m agentline_bridge --env-file "$ENVF" agentline-webhook delete --confirm \
          --service "$INSTANCE"); then
      REMOVED+=("AgentLine webhook for this agent")
    else
      echo "WARNING: could not delete the AgentLine webhook; remove it in AgentLine" >&2
    fi
  fi
fi

# 3. systemd unit
if systemctl list-unit-files "$INSTANCE.service" --no-legend 2>/dev/null | grep -q "$INSTANCE"; then
  systemctl disable --now "$INSTANCE.service" || true
fi
if [[ -f "$UNIT" ]]; then
  rm -f "$UNIT"; systemctl daemon-reload; systemctl reset-failed "$INSTANCE.service" 2>/dev/null || true
  REMOVED+=("systemd unit $UNIT")
fi

# 4. Apache proxy (.htaccess back to the guard; module only if we enabled it)
if [[ -n "$HT" && -f "$HT" ]]; then
  if [[ -n "$APP_DIR" && -f "$APP_DIR/deploy/htaccess.guard" ]]; then
    cp "$APP_DIR/deploy/htaccess.guard" "$HT"; chown www-data:www-data "$HT"
    REMOVED+=("Apache proxy rules in $HT (restored the interim guard)")
  fi
fi
if [[ "$MOD_ENABLED" == "proxy_http" ]]; then
  if grep -rlsE "ProxyPass|\[P[],]|,P\]" /etc/apache2/sites-enabled/ /var/www/*/html/.htaccess 2>/dev/null \
       | grep -v "^$HT\$" | grep -q .; then
    echo "note: other sites appear to use mod_proxy; leaving proxy_http enabled"
  else
    a2dismod -q proxy_http || true
    REMOVED+=("Apache module proxy_http")
  fi
fi
if [[ -n "$HT" ]]; then
  apache2ctl configtest >/dev/null 2>&1 && systemctl reload apache2 || echo "WARNING: apache configtest failed" >&2
fi

# 5. Data and configuration
if [[ -d "$STATE_DIR" ]]; then
  if confirm "Delete $STATE_DIR (database: subscriptions, events, delivery history)?"; then
    rm -rf "$STATE_DIR"; REMOVED+=("data directory $STATE_DIR")
  else
    echo "kept $STATE_DIR"
  fi
fi
if [[ -d "$ETC_DIR" ]]; then
  if confirm "Delete $ETC_DIR (configuration and secrets)?"; then
    rm -rf "$ETC_DIR"; REMOVED+=("config directory $ETC_DIR")
  else
    echo "kept $ETC_DIR"
  fi
fi

# 6. System user
if id "$INSTANCE" >/dev/null 2>&1; then
  if [[ -n "$CREATED_USER" || -z "$APP_DIR" ]]; then
    userdel "$INSTANCE" 2>/dev/null && REMOVED+=("system user $INSTANCE")
  fi
fi

echo
echo "Removed:"
for r in "${REMOVED[@]:-}"; do [[ -n "$r" ]] && echo "  - $r"; done
cat <<MSG

Left for John (JLSAdmin / manual):
  - The dante.jlssrv.com vhost, its Let's Encrypt certificate and the site folder ($APP_DIR) belong to JLSAdmin.
  - If the production AgentLine webhook points at this bridge, remove it:
      DELETE https://api.agentline.cloud/v1/webhooks?agent_id=<agent id>
  - In ChatGPT, remove the "AgentLine Events" plugin (ChatGPT > Plugins).
  - Dante's AgentLine voice prompt and greeting were changed to message-taking (2026-12-12). The
    previous values are in agent-settings-before-*.json inside the final backup; restore them with
    PATCH https://api.agentline.cloud/v1/agents/<agent id> if wanted.
MSG
