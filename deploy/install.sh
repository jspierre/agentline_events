#!/usr/bin/env bash
# Install the Dante gateway (AgentLine MCP Events bridge) on this server.
#
# Usage: sudo deploy/install.sh [options]
#   --instance NAME   system user / unit / directory / database name (default dante-gateway)
#   --port PORT       loopback port for the web process (default 8791)
#   --apache          proxy this site to the gateway through its .htaccess (live web change)
#   --sqlite          use a SQLite file instead of MySQL (development without MySQL access)
#   --test-db         also create a <db>_test MySQL database (development instances)
#   --dev             development instance: plain-HTTP cookies, local callbacks allowed
#   --smtp            ask for the SMTP (email) details even if they are already set
#   --no-smtp         don't ask for SMTP details (set them later in the admin panel)
#   --backup-dir DIR  where daily backups go (default /var/www/SITE/backups/NAME when the app is in
#                     /var/www/SITE/html, so the server's nightly S3 backup includes them; else
#                     /var/lib/NAME/backups). Not inside the web root.
#
# Sets up everything the gateway needs outside its folder and records it in
# /var/lib/NAME/install-manifest.txt for deploy/uninstall.sh:
#   apt packages (only those missing), system user, /etc/NAME, /var/lib/NAME,
#   /opt/NAME/venv, MySQL database(s) and user, systemd units NAME-web and
#   NAME-worker, fail2ban filter and jail, and (with --apache) mod_proxy_http
#   plus the site's .htaccess.
#
# MySQL admin access: uses /root/.my.cnf if it works, otherwise asks for an
# admin login (not stored).
set -euo pipefail

INSTANCE=dante-gateway
PORT=8791
APACHE=0
USE_SQLITE=0
TEST_DB=0
DEV=0
SMTP_ASK=auto
STORE_DIR=""
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --instance) INSTANCE="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --apache) APACHE=1; shift ;;
    --sqlite) USE_SQLITE=1; shift ;;
    --test-db) TEST_DB=1; shift ;;
    --dev) DEV=1; shift ;;
    --smtp) SMTP_ASK=yes; shift ;;
    --no-smtp) SMTP_ASK=no; shift ;;
    --backup-dir) STORE_DIR="$2"; shift 2 ;;
    -h|--help) sed -n '2,26p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
[[ "$INSTANCE" =~ ^[a-z][a-z0-9-]{2,31}$ ]] || { echo "bad instance name" >&2; exit 2; }
[[ "$PORT" =~ ^[0-9]+$ ]] || { echo "bad port" >&2; exit 2; }

ETC_DIR="/etc/$INSTANCE"
STATE_DIR="/var/lib/$INSTANCE"
OPT_DIR="/opt/$INSTANCE"
VENV="$OPT_DIR/venv"
ENVF="$ETC_DIR/bridge.env"
MANIFEST="$STATE_DIR/install-manifest.txt"
DB_NAME="${INSTANCE//-/_}"
DB_USER="${DB_NAME:0:32}"
F2B_FILTER="/etc/fail2ban/filter.d/$INSTANCE-admin.conf"
F2B_JAIL="/etc/fail2ban/jail.d/$INSTANCE-admin.local"

record() { grep -qxF "$1" "$MANIFEST" 2>/dev/null || echo "$1" >> "$MANIFEST"; }
setenv() {  # setenv KEY VALUE: set or append KEY=VALUE in the env file
  if grep -qE "^$1=" "$ENVF"; then
    python3 - "$ENVF" "$1" "$2" <<'PY'
import sys
path, key, val = sys.argv[1:]
lines = open(path).read().splitlines()
out = [f"{key}={val}" if l.split("=", 1)[0] == key else l for l in lines]
open(path, "w").write("\n".join(out) + "\n")
PY
  else
    echo "$1=$2" >> "$ENVF"
  fi
}
getenv() { grep -E "^$1=" "$ENVF" 2>/dev/null | head -1 | cut -d= -f2- || true; }
rand() { python3 -c 'import secrets,sys; print(secrets.token_urlsafe(int(sys.argv[1])))' "$1"; }

# 1. System packages (only missing ones; noted so the uninstall can list them)
# Each check tests for what the gateway needs, so an equivalent package already
# present (e.g. mysql-client-8.0 instead of default-mysql-client) is not duplicated.
MISSING=()
command -v python3 >/dev/null || MISSING+=(python3)
python3 -m ensurepip --version >/dev/null 2>&1 || MISSING+=(python3-venv)
command -v sqlite3 >/dev/null || MISSING+=(sqlite3)
command -v mysql >/dev/null && command -v mysqldump >/dev/null || MISSING+=(default-mysql-client)
command -v fail2ban-client >/dev/null || MISSING+=(fail2ban)
command -v curl >/dev/null || MISSING+=(curl)
if [[ ${#MISSING[@]} -gt 0 ]]; then
  echo "installing packages: ${MISSING[*]}"
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q "${MISSING[@]}"
fi
python3 -c 'import sys; assert sys.version_info >= (3, 10), "Python 3.10+ required"'

# 2. System user
CREATED_USER=0
if ! id "$INSTANCE" >/dev/null 2>&1; then
  useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$INSTANCE"
  CREATED_USER=1
fi

# 3. Directories and manifest
install -d -m 0700 -o "$INSTANCE" -g "$INSTANCE" "$STATE_DIR"
touch "$MANIFEST"; chmod 0600 "$MANIFEST"
record "app_dir=$APP_DIR"; record "instance=$INSTANCE"; record "port=$PORT"
for p in "${MISSING[@]:-}"; do [[ -n "$p" ]] && record "apt=$p"; done
[[ $CREATED_USER -eq 1 ]] && record "user=$INSTANCE"
record "dir=$STATE_DIR"
install -d -m 0750 -o root -g "$INSTANCE" "$ETC_DIR"; record "dir=$ETC_DIR"
install -d -m 0755 "$OPT_DIR"; record "dir=$OPT_DIR"

# 4. Python virtualenv with pinned dependencies
if [[ ! -x "$VENV/bin/python" ]]; then
  python3 -m venv "$VENV"
fi
"$VENV/bin/pip" install -q --disable-pip-version-check --upgrade pip
"$VENV/bin/pip" install -q --disable-pip-version-check -r "$APP_DIR/requirements.txt"
chmod -R a+rX "$VENV"
chmod -R a+rX "$APP_DIR/agentline_bridge"

# 5. Configuration (secrets generated once; existing values kept)
if [[ ! -f "$ENVF" ]]; then
  sed -e "s|^BRIDGE_BIND_PORT=.*|BRIDGE_BIND_PORT=$PORT|" \
      -e "s|^BRIDGE_DB_PATH=.*|BRIDGE_DB_PATH=$STATE_DIR/bridge.db|" \
      "$APP_DIR/deploy/bridge.env.example" > "$ENVF"
  echo "created $ENVF"
fi
chown root:"$INSTANCE" "$ENVF"; chmod 0640 "$ENVF"
# Retired settings (v0.15.3): the pre-OAuth MCP URL token and the hang-up policy. Remove stale lines.
sed -i -E '/^BRIDGE_(MCP_PATH_TOKEN|HANGUP_INBOUND_CALLS|LEGACY_TOKEN_URL_ENABLED|LOG_MESSAGE_BODIES)=/d' "$ENVF"
[[ -n "$(getenv BRIDGE_SECRET_KEY)" ]] || setenv BRIDGE_SECRET_KEY "$(rand 48)"
[[ -n "$(getenv BRIDGE_DATA_KEY)" ]] || setenv BRIDGE_DATA_KEY "$("$VENV/bin/python" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
setenv BRIDGE_BIND_PORT "$PORT"

# 5b. Daily backup folder (John, 2026-12-12: inside /var/www so the nightly whole-server S3 backup has it)
if [[ -z "$STORE_DIR" ]]; then
  STORE_DIR="$(getenv BRIDGE_BACKUP_DIR)"
  if [[ -z "$STORE_DIR" ]]; then
    if [[ "$APP_DIR" =~ ^/var/www/[^/]+/[^/]+$ ]]; then STORE_DIR="$(dirname "$APP_DIR")/backups/$INSTANCE"
    else STORE_DIR="$STATE_DIR/backups"; fi
  fi
fi
[[ "$STORE_DIR" = /* && "$STORE_DIR" != *" "* ]] || { echo "bad backup directory: $STORE_DIR" >&2; exit 2; }
case "$STORE_DIR/" in "$APP_DIR"/*) echo "the backup directory can't be inside the app folder" >&2; exit 2 ;; esac
PARENT="$(dirname "$STORE_DIR")"
if [[ ! -d "$PARENT" ]]; then install -d -m 0755 "$PARENT"; record "backupparent=$PARENT"; fi
install -d -m 0700 -o "$INSTANCE" -g "$INSTANCE" "$STORE_DIR"; record "backupdir=$STORE_DIR"
OLD="$STATE_DIR/backups"
if [[ "$STORE_DIR" != "$OLD" && -d "$OLD" ]]; then  # move backups made before the folder changed
  find "$OLD" -maxdepth 1 -name 'backup-*.json.gz' -exec mv -n {} "$STORE_DIR/" \;
  chown -R "$INSTANCE:$INSTANCE" "$STORE_DIR"; chmod 0600 "$STORE_DIR"/backup-* 2>/dev/null || true
  rmdir "$OLD" 2>/dev/null || true
fi
setenv BRIDGE_BACKUP_DIR "$STORE_DIR"
echo "daily backups: $STORE_DIR"
if [[ $DEV -eq 1 ]]; then
  setenv BRIDGE_COOKIE_SECURE false
  setenv BRIDGE_DEV_ALLOW_LOCAL_CALLBACKS true
fi

# 6. Database
if [[ $USE_SQLITE -eq 1 ]]; then
  setenv BRIDGE_DATABASE_URL ""
  echo "using SQLite at $(getenv BRIDGE_DB_PATH)"
elif [[ -n "$(getenv BRIDGE_DATABASE_URL)" ]]; then
  echo "keeping the existing BRIDGE_DATABASE_URL"
else
  ADMIN_CNF=""
  if mysql -N -e "SELECT 1" >/dev/null 2>&1; then
    MYSQL=(mysql)
  else
    [[ -t 0 ]] || { echo "MySQL admin access needed: fill in /root/.my.cnf or run interactively" >&2; exit 1; }
    read -r -p "MySQL admin user: " MU
    read -r -s -p "MySQL admin password: " MP; echo
    ADMIN_CNF="$(mktemp)"; chmod 600 "$ADMIN_CNF"
    printf '[client]\nuser=%s\npassword=%s\n' "$MU" "$MP" > "$ADMIN_CNF"
    unset MP
    MYSQL=(mysql --defaults-extra-file="$ADMIN_CNF")
    "${MYSQL[@]}" -N -e "SELECT 1" >/dev/null
  fi
  SOCK="$("${MYSQL[@]}" -N -e "SELECT @@socket")"
  DB_PW="$(rand 24)"
  DBS=("$DB_NAME"); [[ $TEST_DB -eq 1 ]] && DBS+=("${DB_NAME}_test")
  SQL="CREATE USER IF NOT EXISTS '$DB_USER'@'localhost' IDENTIFIED BY '$DB_PW'; ALTER USER '$DB_USER'@'localhost' IDENTIFIED BY '$DB_PW';"
  for d in "${DBS[@]}"; do
    SQL+=" CREATE DATABASE IF NOT EXISTS \`$d\` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;"
    SQL+=" GRANT ALL PRIVILEGES ON \`$d\`.* TO '$DB_USER'@'localhost';"
    record "mysql_db=$d"
  done
  "${MYSQL[@]}" -e "$SQL"
  record "mysql_user=$DB_USER"
  setenv BRIDGE_DATABASE_URL "mysql+pymysql://$DB_USER:$DB_PW@localhost/$DB_NAME?unix_socket=$SOCK&charset=utf8mb4"
  if [[ $TEST_DB -eq 1 ]]; then
    setenv BRIDGE_TEST_DATABASE_URL "mysql+pymysql://$DB_USER:$DB_PW@localhost/${DB_NAME}_test?unix_socket=$SOCK&charset=utf8mb4"
  fi
  unset DB_PW
  [[ -n "$ADMIN_CNF" ]] && rm -f "$ADMIN_CNF"
  echo "MySQL database(s) ${DBS[*]} and user $DB_USER ready"
fi

# 7. Schema migrations
sudo -u "$INSTANCE" env BRIDGE_ENV_FILE="$ENVF" bash -c "cd '$APP_DIR' && '$VENV/bin/python' -m agentline_bridge init-db"

# 7b. Email (SMTP) for call notifications. Stored as admin panel settings (password encrypted);
#     everything here can be changed later at /admin/settings.
app_cli() { sudo -u "$INSTANCE" env BRIDGE_ENV_FILE="$ENVF" bash -c "cd '$APP_DIR' && '$VENV/bin/python' -m agentline_bridge $*"; }
if [[ "$SMTP_ASK" != no && -t 0 ]]; then
  if [[ "$SMTP_ASK" == yes ]] || ! app_cli settings list | grep -qE '^smtp_host +[^ (]'; then
    echo
    echo "Email for incoming calls (SMTP). Leave the server blank to skip; you can set it in the admin panel later."
    read -r -p "  SMTP server (e.g. smtp.example.com): " S_HOST
    if [[ -n "$S_HOST" ]]; then
      read -r -p "  Port [587]: " S_PORT; S_PORT="${S_PORT:-587}"
      read -r -p "  Security: starttls, ssl or none [starttls]: " S_SEC; S_SEC="${S_SEC:-starttls}"
      read -r -p "  Username (blank if none): " S_USER
      S_PASS=""
      if [[ -n "$S_USER" ]]; then read -r -s -p "  Password: " S_PASS; echo; fi
      read -r -p "  From name [Dante Gateway]: " S_FROM_NAME; S_FROM_NAME="${S_FROM_NAME:-Dante Gateway}"
      read -r -p "  From address: " S_FROM
      read -r -p "  Your email address (the account email: call messages, approvals and alerts go here): " S_TO
      for kv in "smtp_host=$S_HOST" "smtp_port=$S_PORT" "smtp_security=$S_SEC" "smtp_user=$S_USER" \
                "smtp_from_name=$S_FROM_NAME" "smtp_from=$S_FROM" "call_email_to=$S_TO"; do
        k="${kv%%=*}"; v="${kv#*=}"
        printf '%s\n' "$v" | app_cli settings set "$k" >/dev/null || echo "WARNING: $k not saved (fix it in the admin panel)" >&2
      done
      if [[ -n "$S_PASS" ]]; then
        printf '%s\n' "$S_PASS" | app_cli settings set smtp_password >/dev/null || echo "WARNING: SMTP password not saved" >&2
      fi
      unset S_PASS
      echo "  Saved. Incoming calls still go to Dante until you choose email at /admin/settings."
    fi
  fi
fi

# 8. systemd units
HARD="$(sed -e "s|@INSTANCE@|$INSTANCE|g" -e "s|@BACKUP_DIR@|$STORE_DIR|g" "$APP_DIR/deploy/hardening.conf")"
for kind in web worker; do
  UNIT="/etc/systemd/system/$INSTANCE-$kind.service"
  python3 - "$APP_DIR/deploy/gateway-$kind.service" "$UNIT" "$INSTANCE" "$APP_DIR" "$VENV" "$PORT" "$HARD" <<'PY'
import sys
src, dst, inst, app, venv, port, hard = sys.argv[1:]
s = open(src).read()
for k, v in {"@INSTANCE@": inst, "@APP_DIR@": app, "@VENV@": venv, "@PORT@": port, "@HARDENING@": hard}.items():
    s = s.replace(k, v)
open(dst, "w").write(s)
PY
  chmod 0644 "$UNIT"; record "systemd=$UNIT"
done
systemctl daemon-reload
systemctl enable -q "$INSTANCE-web.service" "$INSTANCE-worker.service"
systemctl restart "$INSTANCE-web.service" "$INSTANCE-worker.service"  # picks up changes on a re-run

# 9. fail2ban jail for the admin login
sed -e "s|@INSTANCE@|$INSTANCE|g" "$APP_DIR/deploy/fail2ban-filter.conf" > "$F2B_FILTER"
sed -e "s|@INSTANCE@|$INSTANCE|g" "$APP_DIR/deploy/fail2ban-jail.conf" > "$F2B_JAIL"
chmod 0644 "$F2B_FILTER" "$F2B_JAIL"
record "fail2ban=$F2B_FILTER"; record "fail2ban=$F2B_JAIL"
systemctl is-active --quiet fail2ban && { fail2ban-client reload >/dev/null || echo "WARNING: fail2ban reload failed" >&2; }

# 10. Optional: Apache proxy (live web server change)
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

# 11. Check
ok=0
for _ in $(seq 1 20); do
  sleep 1
  if curl -fsS "http://127.0.0.1:$PORT/ready" >/dev/null 2>&1; then ok=1; break; fi
done
if [[ $ok -eq 1 ]]; then
  echo "gateway $INSTANCE is up on 127.0.0.1:$PORT (web + worker)"
else
  echo "WARNING: not ready yet; see journalctl -u $INSTANCE-web -u $INSTANCE-worker" >&2
fi

cat <<MSG

Installed. Manifest: $MANIFEST
Next steps:
  - create the admin user (prints a QR code for your authenticator app):
      sudo deploy/admin.sh --instance $INSTANCE create <username>
  - MCP URL for ChatGPT (OAuth): sudo deploy/show-mcp-url.sh --instance $INSTANCE
MSG
