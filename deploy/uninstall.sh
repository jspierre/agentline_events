#!/usr/bin/env bash
# Remove everything deploy/install.sh (or the app later) put outside the app folder.
#
# Usage: sudo deploy/uninstall.sh [--instance NAME] [--yes] [--backup-dir DIR] [--no-backup]
#
#   --yes          do not prompt (still makes a backup unless --no-backup)
#   --backup-dir   where to write the final backup (default /root)
#   --no-backup    skip the final database/config backup
#
# Removes: systemd units NAME-web and NAME-worker, fail2ban filter and jail
# (then reloads fail2ban), the Apache proxy rules (and mod_proxy_http if the
# install enabled it and nothing else uses it), MySQL database(s) and user,
# /var/lib/NAME, the backup folder (with the CRM's photos and files), /etc/NAME, /opt/NAME (the venv) and the system user.
# Leaves shared apt packages installed and lists the ones the install added.
set -euo pipefail

INSTANCE=dante-gateway
ASSUME_YES=0
BACKUP=1
BACKUP_DIR=/root

while [[ $# -gt 0 ]]; do
  case "$1" in
    --instance) INSTANCE="$2"; shift 2 ;;
    --yes) ASSUME_YES=1; shift ;;
    --backup-dir) BACKUP_DIR="$2"; shift 2 ;;
    --no-backup) BACKUP=0; shift ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
[[ "$INSTANCE" =~ ^[a-z][a-z0-9-]{2,31}$ ]] || { echo "bad instance name" >&2; exit 2; }

ETC_DIR="/etc/$INSTANCE"
STATE_DIR="/var/lib/$INSTANCE"
OPT_DIR="/opt/$INSTANCE"
ENVF="$ETC_DIR/bridge.env"
MANIFEST="$STATE_DIR/install-manifest.txt"
REMOVED=()
KEPT=()

confirm() {
  [[ $ASSUME_YES -eq 1 ]] && return 0
  read -r -p "$1 [y/N] " a; [[ "$a" =~ ^[Yy] ]]
}
confirm_typed() {  # permanent remote changes: always a typed "yes", never assumed by --yes
  if [[ $ASSUME_YES -eq 1 || ! -t 0 ]]; then return 1; fi
  read -r -p "$1 Type yes to confirm: " a; [[ "$a" == "yes" ]]
}
mget() { grep -E "^$1=" "$MANIFEST" 2>/dev/null | cut -d= -f2- || true; }

echo "Uninstalling $INSTANCE"
[[ -f "$MANIFEST" ]] || echo "note: no manifest at $MANIFEST; removing default locations only"
APP_DIR="$(mget app_dir | head -1)"
HT="$(mget htaccess | head -1)"
MOD_ENABLED="$(mget apache_mod_enabled)"
CREATED_USER="$(mget user)"
mapfile -t DBS < <(mget mysql_db)
DB_USER="$(mget mysql_user | head -1)"
mapfile -t UNITS < <(mget systemd)
mapfile -t F2B < <(mget fail2ban)
mapfile -t APT_ADDED < <(mget apt)
[[ ${#UNITS[@]} -gt 0 ]] || UNITS=("/etc/systemd/system/$INSTANCE-web.service" "/etc/systemd/system/$INSTANCE-worker.service")
[[ ${#F2B[@]} -gt 0 ]] || F2B=("/etc/fail2ban/filter.d/$INSTANCE-admin.conf" "/etc/fail2ban/jail.d/$INSTANCE-admin.local")

# MySQL admin access (only needed if the install created databases)
MYSQL=()
DUMP=()
ADMIN_CNF=""
cleanup() { if [[ -n "$ADMIN_CNF" ]]; then rm -f "$ADMIN_CNF"; fi; }
trap cleanup EXIT
if [[ ${#DBS[@]} -gt 0 || -n "$DB_USER" ]]; then
  if mysql -N -e "SELECT 1" >/dev/null 2>&1; then
    MYSQL=(mysql); DUMP=(mysqldump)
  elif [[ -t 0 && $ASSUME_YES -eq 0 ]]; then
    read -r -p "MySQL admin user (blank to skip the database steps): " MU
    if [[ -n "$MU" ]]; then
      read -r -s -p "MySQL admin password: " MP; echo
      ADMIN_CNF="$(mktemp)"; chmod 600 "$ADMIN_CNF"
      printf '[client]\nuser=%s\npassword=%s\n' "$MU" "$MP" > "$ADMIN_CNF"; unset MP
      MYSQL=(mysql --defaults-extra-file="$ADMIN_CNF"); DUMP=(mysqldump --defaults-extra-file="$ADMIN_CNF")
    fi
  fi
  [[ ${#MYSQL[@]} -gt 0 ]] || echo "WARNING: no MySQL admin access; databases and user will be left in place" >&2
fi

# 1. Final backup (database, config, saved AgentLine settings) before anything is removed
if [[ $BACKUP -eq 1 && ( -d "$STATE_DIR" || -d "$ETC_DIR" ) ]]; then
  if [[ $ASSUME_YES -eq 1 ]] || confirm "Write a final backup to $BACKUP_DIR first?"; then
    TS="$(date +%Y%m%d-%H%M%S)"
    OUT="$BACKUP_DIR/$INSTANCE-final-$TS.tar.gz"
    TMP="$(mktemp -d)"; chmod 700 "$TMP"
    if [[ -f "$STATE_DIR/bridge.db" ]]; then
      if command -v sqlite3 >/dev/null; then sqlite3 "$STATE_DIR/bridge.db" ".backup '$TMP/bridge.db'"
      else cp -p "$STATE_DIR/bridge.db" "$TMP/"; fi
    fi
    if [[ ${#MYSQL[@]} -gt 0 ]]; then
      for d in "${DBS[@]}"; do
        [[ "$d" == *_test ]] && continue
        "${DUMP[@]}" --single-transaction --no-tablespaces --routines "$d" > "$TMP/$d.sql" \
          || echo "WARNING: mysqldump of $d failed" >&2
      done
    fi
    [[ -f "$ENVF" ]] && cp -p "$ENVF" "$TMP/"
    cp -p "$STATE_DIR"/agent-settings-before-*.json "$TMP/" 2>/dev/null || true
    FILES_IN="$(mget backupdir | head -1)"; FILES_IN="${FILES_IN:-$STATE_DIR/backups}"  # photos and files from the CRM
    MORE=(); [[ -d "$FILES_IN/files" ]] && MORE=(-C "$FILES_IN" files)
    (umask 077; tar -C "$TMP" -czf "$OUT" . "${MORE[@]}")
    rm -rf "$TMP"
    echo "backup written: $OUT (contains secrets and message text; mode 0600)"
  fi
fi

# 2. AgentLine webhook (remote): remove it while the API key is still available
if [[ -f "$ENVF" ]] && grep -qE '^BRIDGE_AGENTLINE_WEBHOOK_ENABLED=(true|1|yes)' "$ENVF" \
     && grep -qE '^BRIDGE_AGENTLINE_API_KEY=.+' "$ENVF" && [[ -n "$APP_DIR" && -x "$OPT_DIR/venv/bin/python" ]]; then
  if confirm "Delete this gateway's AgentLine webhook (it points at this gateway)?"; then
    if (cd "$APP_DIR" && "$OPT_DIR/venv/bin/python" -m agentline_bridge --env-file "$ENVF" \
          agentline-webhook delete --confirm --service "$INSTANCE"); then
      REMOVED+=("AgentLine webhook for this agent")
    else
      echo "WARNING: could not delete the AgentLine webhook; remove it in AgentLine" >&2
    fi
  fi
fi

# 2b. AgentLine phone number and agent (remote, permanent; the guided setup bought/created them)
AGENT_ID="$(grep -E '^BRIDGE_AGENTLINE_AGENT_ID=' "$ENVF" 2>/dev/null | cut -d= -f2- || true)"
NUMBER="$(grep -E '^BRIDGE_AGENTLINE_NUMBER=' "$ENVF" 2>/dev/null | cut -d= -f2- || true)"
if [[ -n "$AGENT_ID" ]] && grep -qE '^BRIDGE_AGENTLINE_API_KEY=.+' "$ENVF" && [[ -n "$APP_DIR" && -x "$OPT_DIR/venv/bin/python" ]]; then
  al() { (cd "$APP_DIR" && "$OPT_DIR/venv/bin/python" -m agentline_bridge --env-file "$ENVF" agentline-webhook "$@" --confirm --service "$INSTANCE"); }
  if [[ -n "$NUMBER" ]]; then
    echo "The phone number ${NUMBER} costs money every 30 days until it is released. Releasing is permanent:"
    echo "the number stops working and can't be got back. Keep it if it will be used again."
    if confirm_typed "Release ${NUMBER} at AgentLine?"; then
      if al release-number; then REMOVED+=("AgentLine phone number $NUMBER (released)")
      else KEPT+=("AgentLine phone number $NUMBER (release failed; release it in AgentLine's dashboard)"); fi
    else
      KEPT+=("AgentLine phone number $NUMBER (still billed; release it in AgentLine's dashboard when done)")
    fi
  fi
  if confirm_typed "Delete the AgentLine agent ${AGENT_ID} (its voice settings and notes)?"; then
    if al delete-agent; then REMOVED+=("AgentLine agent $AGENT_ID")
    else KEPT+=("AgentLine agent $AGENT_ID (delete failed; remove it in AgentLine's dashboard)"); fi
  else
    KEPT+=("AgentLine agent $AGENT_ID")
  fi
fi

# 3. systemd units
for u in "${UNITS[@]}"; do
  name="$(basename "$u")"
  systemctl disable --now "$name" >/dev/null 2>&1 || true
  if [[ -f "$u" ]]; then
    rm -f "$u"; REMOVED+=("systemd unit $u")
  fi
  systemctl reset-failed "$name" 2>/dev/null || true
done
systemctl daemon-reload

# 4. fail2ban
F2B_CHANGED=0
for f in "${F2B[@]}"; do
  if [[ -f "$f" ]]; then rm -f "$f"; REMOVED+=("fail2ban file $f"); F2B_CHANGED=1; fi
done
if [[ $F2B_CHANGED -eq 1 ]] && systemctl is-active --quiet fail2ban; then
  fail2ban-client reload >/dev/null || echo "WARNING: fail2ban reload failed" >&2
fi

# 5. Apache proxy (.htaccess back to the guard; module only if we enabled it)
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
  if apache2ctl configtest >/dev/null 2>&1; then systemctl reload apache2
  else echo "WARNING: apache configtest failed" >&2; fi
fi

# 6. MySQL databases and user
if [[ ${#MYSQL[@]} -gt 0 ]]; then
  for d in "${DBS[@]}"; do
    if confirm "Drop MySQL database $d?"; then
      "${MYSQL[@]}" -e "DROP DATABASE IF EXISTS \`$d\`" && REMOVED+=("MySQL database $d")
    else
      KEPT+=("MySQL database $d")
    fi
  done
  if [[ -n "$DB_USER" ]]; then
    if confirm "Drop MySQL user $DB_USER?"; then
      "${MYSQL[@]}" -e "DROP USER IF EXISTS '$DB_USER'@'localhost'" && REMOVED+=("MySQL user $DB_USER")
    else
      KEPT+=("MySQL user $DB_USER")
    fi
  fi
elif [[ ${#DBS[@]} -gt 0 || -n "$DB_USER" ]]; then
  for d in "${DBS[@]}"; do KEPT+=("MySQL database $d (no admin access)"); done
  [[ -n "$DB_USER" ]] && KEPT+=("MySQL user $DB_USER (no admin access)")
fi

# 7. Data, configuration and virtualenv
STORE_DIR="$(mget backupdir)"; STORE_PARENT="$(mget backupparent)"
if [[ -n "$STORE_DIR" && -d "$STORE_DIR" && "$STORE_DIR" != "$STATE_DIR"/* ]]; then
  if confirm "Delete $STORE_DIR (daily backups, and the photos and files saved in the CRM)?"; then
    rm -rf "$STORE_DIR"; REMOVED+=("daily backups, photos and files $STORE_DIR")
    [[ -n "$STORE_PARENT" ]] && rmdir "$STORE_PARENT" 2>/dev/null && REMOVED+=("empty folder $STORE_PARENT")
  else KEPT+=("daily backups, photos and files $STORE_DIR"); fi
fi
if [[ -d "$STATE_DIR" ]]; then
  if confirm "Delete $STATE_DIR (SQLite database if any, saved settings, manifest)?"; then
    rm -rf "$STATE_DIR"; REMOVED+=("data directory $STATE_DIR")
  else KEPT+=("$STATE_DIR"); fi
fi
if [[ -d "$ETC_DIR" ]]; then
  if confirm "Delete $ETC_DIR (configuration and secrets)?"; then
    rm -rf "$ETC_DIR"; REMOVED+=("config directory $ETC_DIR")
  else KEPT+=("$ETC_DIR"); fi
fi
if [[ -d "$OPT_DIR" ]]; then
  rm -rf "$OPT_DIR"; REMOVED+=("virtualenv $OPT_DIR")
fi

# 8. System user
if id "$INSTANCE" >/dev/null 2>&1; then
  if [[ -n "$CREATED_USER" || -z "$APP_DIR" ]]; then
    userdel "$INSTANCE" 2>/dev/null && REMOVED+=("system user $INSTANCE")
  fi
fi

echo
echo "Removed:"
for r in "${REMOVED[@]:-}"; do [[ -n "$r" ]] && echo "  - $r"; done
if [[ ${#KEPT[@]} -gt 0 ]]; then
  echo "Kept (you chose to, or no access):"
  for r in "${KEPT[@]}"; do echo "  - $r"; done
fi
if [[ ${#APT_ADDED[@]} -gt 0 ]]; then
  echo "Packages the install added (left installed; other apps may use them): ${APT_ADDED[*]}"
fi
cat <<MSG

Left for you (in your server or website control panel, or by hand):
  - The website itself (its web server settings, HTTPS certificate and the site folder
    ${APP_DIR:-the app folder}) belongs to your server or website control panel.
  - If the AgentLine webhook still points here, remove it in AgentLine's dashboard, or:
      DELETE https://api.agentline.cloud/v1/webhooks?agent_id=<agent id>
  - In ChatGPT, remove this gateway's connector.
  - A phone number or agent kept above is still on the AgentLine account (a number is billed until released).
  - For older installs: if the voice's prompt and greeting were changed by hand, the previous values may be
    in agent-settings-before-*.json inside the final backup.
MSG
