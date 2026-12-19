"""Command line: python3 -m agentline_bridge <command>

Administrative commands work on the local database only; there is no
administrative HTTP endpoint.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time

from .config import Config
from .db import Database, current_revision
from .logutil import setup, url_host
from .subscriptions import iso


def _fmt(ts):
    return iso(ts) if ts else "-"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="agentline_bridge")
    p.add_argument("--env-file", default=os.environ.get("BRIDGE_ENV_FILE", "/etc/dante-gateway/bridge.env"))
    sp = p.add_subparsers(dest="cmd", required=True)
    sp.add_parser("worker", help="run the delivery worker (systemd: <instance>-worker)")
    wd = sp.add_parser("web-dev", help="run the web app with Flask's dev server (development only)")
    wd.add_argument("--port", type=int, default=0)
    sp.add_parser("init-db", help="create or migrate the database (Alembic upgrade head)")
    sp.add_parser("db-sql", help="print the full schema SQL for this database type (no changes; for DBA review)")
    sp.add_parser("gen-secret", help="print a new random secret (BRIDGE_SECRET_KEY)")
    sp.add_parser("gen-data-key", help="print a new data encryption key (BRIDGE_DATA_KEY)")
    ad = sp.add_parser("admin", help="manage admin panel users")
    ad.add_argument("action", choices=["create", "reset-totp", "set-password", "rename", "set-email",
                                           "disable", "enable", "list"])
    ad.add_argument("username", nargs="?")
    ad.add_argument("new_username", nargs="?", help="for rename: the new login name; for set-email: the address")
    st = sp.add_parser("settings", help="show or change admin panel settings (secrets read from stdin)")
    st.add_argument("action", choices=["list", "set", "unset"])
    st.add_argument("name", nargs="?")
    st.add_argument("value", nargs="?", help="omit for secrets: the value is read from stdin")
    mg = sp.add_parser("migrate-from-sqlite", help="copy data from a v0.x SQLite database into this database")
    mg.add_argument("path")
    e = sp.add_parser("emit-test", help="queue a synthetic sms.received event")
    e.add_argument("--from", dest="sender", required=True, help="sender number, E.164")
    e.add_argument("--body", required=True)
    sp.add_parser("subs", help="list subscriptions")
    bk = sp.add_parser("backup", help="write a backup now (default: the backups folder)")
    bk.add_argument("--out", help="file to write (.json.gz)")
    rs = sp.add_parser("restore", help="load a backup into this (fresh) database")
    rs.add_argument("path")
    rs.add_argument("--force", action="store_true", help="replace existing data")
    rs.add_argument("--drill", action="store_true",
                    help="restore drill: switch off email, AgentLine, deliveries and queued texts in the copy")
    al = sp.add_parser("alerts", help="list open alerts")
    al.add_argument("--test", action="store_true", help="queue a test alert email to the alert address")
    d = sp.add_parser("deliveries", help="list recent deliveries")
    d.add_argument("--limit", type=int, default=20)
    d.add_argument("--dead", action="store_true", help="only dead-lettered deliveries")
    r = sp.add_parser("retry-dead", help="requeue dead-lettered deliveries")
    r.add_argument("--id", type=int, help="one delivery id (default: all)")
    sp.add_parser("cleanup", help="expire subscriptions and prune old events now")
    hc = sp.add_parser("calls", help="list inbound calls the bridge hung up")
    hc.add_argument("--limit", type=int, default=20)
    w = sp.add_parser("agentline-webhook", help="show/test/set/delete the AgentLine webhook (run as root)")
    w.add_argument("action", choices=["show", "test", "set", "delete", "call-wake", "release-number",
                                      "delete-agent"])
    w.add_argument("value", nargs="?", choices=["on", "off"], help="for call-wake")
    w.add_argument("--confirm", action="store_true", help="required for set and delete")
    w.add_argument("--service", default="dante-gateway", help="instance name (restarts <name>-web)")
    su = sp.add_parser("setup", help="guided setup: names, email, admin login, AgentLine agent and number, "
                                     "webhook, greeting (run as root; safe to run again)")
    su.add_argument("--instance", default="dante-gateway")
    rc = sp.add_parser("receipts", help="list recent AgentLine webhook receipts")
    rc.add_argument("--limit", type=int, default=20)
    rc.add_argument("--raw", action="store_true", help="also print the most recent raw body (contains message text)")
    args = p.parse_args(argv)

    setup(os.environ.get("BRIDGE_LOG_LEVEL", "INFO"))

    if args.cmd == "gen-secret":
        print(secrets.token_urlsafe(48))
        return 0
    if args.cmd == "gen-data-key":
        from cryptography.fernet import Fernet
        print(Fernet.generate_key().decode())
        return 0
    cfg = Config.load(args.env_file)
    if args.cmd == "db-sql":
        from alembic import command
        from alembic.config import Config as AConfig
        from .db import MIGRATIONS_DIR
        ac = AConfig()
        ac.set_main_option("script_location", MIGRATIONS_DIR)
        ac.set_main_option("sqlalchemy.url", cfg.db_url.replace("%", "%%"))
        command.upgrade(ac, "head", sql=True)
        return 0
    if args.cmd == "worker":
        problems = [p for p in cfg.validate_for_serving() if "SECRET_KEY" not in p]
        if problems:
            for p_ in problems:
                print("config:", p_, file=sys.stderr)
            return 2
        from .worker import run
        run(cfg)
        return 0
    if args.cmd == "web-dev":
        from .web import create_app
        app = create_app(cfg)
        app.run(host="127.0.0.1", port=args.port or cfg.bind_port, debug=False, threaded=True)
        return 0

    if args.cmd == "setup":
        from .setup_wizard import run as setup_run
        return setup_run(args.env_file, args.instance)

    if args.cmd == "agentline-webhook":
        from .agentline_admin import run
        return run(args, args.env_file)

    if args.cmd == "serve":
        print("'serve' was replaced by the web process (gunicorn) and 'worker'; see README", file=sys.stderr)
        return 2

    db = Database(cfg.db_url)
    from . import settings as settings_mod
    settings_mod.refresh(cfg, db, force=True)  # panel settings apply to CLI commands too
    if args.cmd == "init-db":
        print(f"database {db.engine.url.render_as_string(hide_password=True)} at revision {current_revision(db.engine)}")
    elif args.cmd == "admin":
        return _admin(args, cfg, db)
    elif args.cmd == "settings":
        return _settings(args, cfg, db)
    elif args.cmd == "migrate-from-sqlite":
        from .migrate_sqlite import migrate
        print(json.dumps(migrate(args.path, db), indent=2))
    elif args.cmd == "emit-test":
        from .delivery import enqueue_event, synthetic_sms
        data = synthetic_sms(cfg, sender=args.sender, body=args.body)
        res = enqueue_event(db, cfg, name="sms.received", data=data, source="synthetic",
                            provider_event_id=None, occurred_at=data["receivedAt"])
        print(json.dumps(res))
        if res["deliveries"] == 0:
            print("warning: no active subscription matched; nothing will be delivered", file=sys.stderr)
    elif args.cmd == "backup":
        import time as _t
        from .backup import backup_dir, dump
        out = args.out
        if not out:
            os.makedirs(backup_dir(cfg), mode=0o700, exist_ok=True)
            out = os.path.join(backup_dir(cfg), _t.strftime("backup-%Y%m%d-%H%M%S.json.gz"))
        print(json.dumps({"path": out, **dump(db, out)}))
    elif args.cmd == "restore":
        from .backup import BackupError, neutralize, restore
        try:
            res = restore(db, args.path, force=args.force)
            if args.drill:
                neutralize(db, cfg)
                res["drill"] = "email, AgentLine, deliveries and queued texts switched off in this copy"
            print(json.dumps(res))
        except BackupError as e:
            print(f"restore refused: {e}", file=sys.stderr)
            return 1
    elif args.cmd == "alerts":
        from .alerts import _send, active, recipient
        if args.test:
            ok = _send(db, cfg, f"alert:test:{int(time.time())}", f"[{cfg.app_name}] Test alert",
                       f"This is a test of the {cfg.app_name}'s alert emails. Nothing is wrong.\n", direct=False)
            print("queued" if ok else "not sent: email isn't set up or no alert address", "->",
                  "set" if recipient(cfg) else "no address")
            return 0 if ok else 1
        for a in active(db):
            print(f"{a['akey']}: {a['title']} (since {a['first_seen']}) {a['detail']}")
    elif args.cmd == "subs":
        for s in db.query("SELECT * FROM subscriptions ORDER BY created_at DESC"):
            print(f"{s['id']}  {s['status']:<12} {s['name']:<14} args={s['arguments_json']} "
                  f"host={url_host(s['url'])} expires={_fmt(s['expires_at'])} "
                  f"last_delivery={_fmt(s['last_delivery_at'])} last_error={s['last_error'] or '-'}")
    elif args.cmd == "deliveries":
        where = "WHERE d.status='dead'" if args.dead else ""
        for r_ in db.query(f"SELECT d.*, e.name FROM deliveries d JOIN events e USING(event_id) {where} "
                           "ORDER BY d.id DESC LIMIT ?", (args.limit,)):
            lat = f"{r_['delivered_at'] - r_['created_at']}s" if r_["delivered_at"] else "-"
            print(f"#{r_['id']} {r_['status']:<9} {r_['name']} event={r_['event_id']} sub={r_['subscription_id']} "
                  f"attempts={r_['attempts']} last={r_['last_status'] or r_['last_error'] or '-'} "
                  f"created={_fmt(r_['created_at'])} latency={lat}")
    elif args.cmd == "retry-dead":
        now = int(time.time())
        if args.id:
            n = db.execute("UPDATE deliveries SET status='pending', attempts=0, next_attempt_at=? "
                           "WHERE id=? AND status='dead'", (now, args.id)).rowcount
        else:
            n = db.execute("UPDATE deliveries SET status='pending', attempts=0, next_attempt_at=? "
                           "WHERE status='dead'", (now,)).rowcount
        print(f"requeued {n}")
    elif args.cmd == "calls":
        from .logutil import mask_phone
        for r_ in db.query("SELECT * FROM call_hangups ORDER BY id DESC LIMIT ?", (args.limit,)):
            print(f"#{r_['id']} {_fmt(r_['received_at'])} {r_['call_id']} from={mask_phone(r_['caller'])} "
                  f"{r_['outcome']} http={r_['http_status'] or '-'} error={r_['error'] or '-'} "
                  f"attempts={r_['attempts']} took={r_['finished_at'] - r_['received_at']}s")
    elif args.cmd == "receipts":
        rows = db.query("SELECT * FROM webhook_receipts ORDER BY id DESC LIMIT ?", (args.limit,))
        for r_ in rows:
            print(f"#{r_['id']} {_fmt(r_['received_at'])} type={r_['event_type'] or '-'} "
                  f"provider_id={r_['provider_event_id'] or '-'} sig_ok={r_['signature_ok']} "
                  f"outcome={r_['outcome']} remote={r_['remote']}")
        if args.raw:
            raw = next((r_["raw_body"] for r_ in rows if r_["raw_body"]), None)
            print("\nmost recent raw body:\n" + (raw or "(none stored)"))
    elif args.cmd == "cleanup":
        from .delivery import DeliveryWorker
        from .netguard import SafeTransport
        print(json.dumps(DeliveryWorker(cfg, db, SafeTransport()).cleanup()))
    return 0


def _admin(args, cfg, db) -> int:
    import getpass
    from . import auth
    if args.action == "list":
        for u in db.query("SELECT username, email, created_at, last_login_at, totp_confirmed, disabled FROM admin_users"):
            print(f"{u['username']}  email={u['email'] or '-'}  created={_fmt(u['created_at'])} last_login={_fmt(u['last_login_at'])} "
                  f"totp_confirmed={bool(u['totp_confirmed'])} disabled={bool(u['disabled'])}")
        return 0
    if not args.username:
        print("username required", file=sys.stderr)
        return 2
    try:
        if args.action == "rename":
            if not args.new_username:
                print("usage: admin rename OLD_NAME NEW_NAME", file=sys.stderr)
                return 2
            auth.rename_user(db, args.username, args.new_username)
            print(f"renamed {args.username} to {args.new_username.strip()}; existing sessions signed out")
            return 0
        if args.action == "set-email":
            if not args.new_username:
                print("usage: admin set-email LOGIN_NAME ADDRESS", file=sys.stderr)
                return 2
            auth.set_email(cfg, db, args.username, args.new_username)
            print(f"account email for {args.username} set to {args.new_username.strip()} (no confirmation link)")
            return 0
        if args.action in ("create", "set-password"):
            pw = getpass.getpass("New password (12+ characters): ")
            if pw != getpass.getpass("Repeat: "):
                print("passwords don't match", file=sys.stderr)
                return 2
            if args.action == "set-password":
                auth.set_password(db, args.username, pw)
                print("password changed; existing sessions signed out")
                return 0
            uri = auth.create_user(cfg, db, args.username, pw)
        elif args.action == "reset-totp":
            uri = auth.reset_totp(cfg, db, args.username)
        else:
            auth.set_disabled(db, args.username, args.action == "disable")
            print(f"{args.username} {args.action}d")
            return 0
    except auth.AuthError as e:
        print("error:", e, file=sys.stderr)
        return 1
    _print_totp(uri)
    return 0


def _settings(args, cfg, db) -> int:
    from . import settings as S
    if args.action == "list":
        rows = S.overrides(db)
        for s in S.SETTINGS:
            cur = getattr(cfg, s.name)
            shown = ("(set)" if cur else "(not set)") if s.kind == "secret" else S.to_text(s, cur)
            src = "panel" if s.name in rows else "config file"
            print(f"{s.name:28} {shown:40} [{src}]{'  advanced' if s.advanced else ''}")
        return 0
    if args.name not in S.BY_NAME:
        print(f"unknown setting {args.name!r}; see 'settings list'", file=sys.stderr)
        return 2
    s = S.BY_NAME[args.name]
    if args.action == "unset":
        S.reset(cfg, db, s.name, "cli")
        print(f"{s.name} back to the config-file default")
        return 0
    raw = args.value
    if raw is None:
        raw = sys.stdin.readline().rstrip("\n")
    elif s.kind == "secret":
        print("pass secrets on stdin, not the command line", file=sys.stderr)
        return 2
    try:
        value = raw if s.kind == "secret" else S.parse(s, raw)
    except S.SettingError as e:
        print(f"{s.name}: {e}", file=sys.stderr)
        return 2
    S.put(cfg, db, s.name, value, "cli")
    from .auth import audit
    audit(db, "cli", "setting.change", {"name": s.name, "value": "(secret)" if s.kind == "secret" else S.to_text(s, value)})
    print(f"{s.name} saved")
    return 0


def _print_totp(uri: str) -> None:
    import segno
    from urllib.parse import parse_qs, urlsplit
    secret = parse_qs(urlsplit(uri).query)["secret"][0]
    print("\nScan this with your authenticator app (Google Authenticator, 1Password, Authy, ...):\n")
    segno.make(uri, error="m").terminal(compact=True)
    print("\nOr enter this key manually:", " ".join(secret[i:i + 4] for i in range(0, len(secret), 4)))
    print("The first successful sign-in confirms it. Treat this key like a password.\n")


if __name__ == "__main__":
    sys.exit(main())
