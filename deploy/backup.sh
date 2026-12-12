#!/usr/bin/env bash
# Backups, as the service user with the installed venv and config.
# Usage: sudo deploy/backup.sh [--instance NAME] now | list | restore FILE [--force] [--drill]
#   now      write a backup now (to BRIDGE_BACKUP_DIR, normally /var/www/SITE/backups/NAME)
#   list     list the backups there
#   restore  stop both services, load FILE into this instance's database, start them again.
#            Refuses a database that already has data unless --force (which replaces everything).
#            --drill: for a test restore on a scratch install. Switches off email, AgentLine, deliveries to
#            ChatGPT and queued texts in the copy, so it can't act as the real gateway. ALWAYS use it
#            anywhere but the real instance.
set -euo pipefail
INSTANCE=dante-gateway
if [[ "${1:-}" == "--instance" ]]; then INSTANCE="$2"; shift 2; fi
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$APP_DIR"
run() { sudo -u "$INSTANCE" env BRIDGE_ENV_FILE="/etc/$INSTANCE/bridge.env" "/opt/$INSTANCE/venv/bin/python" -m agentline_bridge "$@"; }
case "${1:-}" in
  now) run backup ;;
  list) D=$(grep -E '^BRIDGE_BACKUP_DIR=' "/etc/$INSTANCE/bridge.env" | cut -d= -f2-); D=${D:-/var/lib/$INSTANCE/backups}
        ls -l "$D" 2>/dev/null || echo "no backups yet in $D" ;;
  restore)
    FILE="${2:?usage: restore FILE [--force]}"; shift 2
    [[ -r "$FILE" ]] || { echo "can't read $FILE" >&2; exit 1; }
    TMP=$(mktemp -d); chmod 0711 "$TMP"; install -m 0600 -o "$INSTANCE" "$FILE" "$TMP/restore.json.gz"
    systemctl stop "$INSTANCE-web" "$INSTANCE-worker"
    rc=0; run restore "$TMP/restore.json.gz" "$@" || rc=$?
    rm -rf "$TMP"
    systemctl start "$INSTANCE-web" "$INSTANCE-worker"
    exit $rc ;;
  *) sed -n '2,10p' "$0"; exit 2 ;;
esac
