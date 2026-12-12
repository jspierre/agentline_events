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
from .db import Database, schema_version
from .logutil import setup, url_host
from .subscriptions import iso


def _fmt(ts):
    return iso(ts) if ts else "-"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="agentline_bridge")
    p.add_argument("--env-file", default=os.environ.get("BRIDGE_ENV_FILE", "/etc/agentline-bridge/bridge.env"))
    sp = p.add_subparsers(dest="cmd", required=True)
    sp.add_parser("serve", help="run the HTTP service and delivery worker")
    sp.add_parser("init-db", help="create or migrate the database")
    sp.add_parser("gen-token", help="print a new random MCP path token")
    e = sp.add_parser("emit-test", help="queue a synthetic sms.received event")
    e.add_argument("--from", dest="sender", required=True, help="sender number, E.164")
    e.add_argument("--body", required=True)
    sp.add_parser("subs", help="list subscriptions")
    d = sp.add_parser("deliveries", help="list recent deliveries")
    d.add_argument("--limit", type=int, default=20)
    d.add_argument("--dead", action="store_true", help="only dead-lettered deliveries")
    r = sp.add_parser("retry-dead", help="requeue dead-lettered deliveries")
    r.add_argument("--id", type=int, help="one delivery id (default: all)")
    sp.add_parser("cleanup", help="expire subscriptions and prune old events now")
    hc = sp.add_parser("calls", help="list inbound calls the bridge hung up")
    hc.add_argument("--limit", type=int, default=20)
    w = sp.add_parser("agentline-webhook", help="show/test/set/delete the AgentLine webhook (run as root)")
    w.add_argument("action", choices=["show", "test", "set", "delete", "call-wake"])
    w.add_argument("value", nargs="?", choices=["on", "off"], help="for call-wake")
    w.add_argument("--confirm", action="store_true", help="required for set and delete")
    w.add_argument("--service", default="agentline-bridge")
    rc = sp.add_parser("receipts", help="list recent AgentLine webhook receipts")
    rc.add_argument("--limit", type=int, default=20)
    rc.add_argument("--raw", action="store_true", help="also print the most recent raw body (contains message text)")
    args = p.parse_args(argv)

    setup(os.environ.get("BRIDGE_LOG_LEVEL", "INFO"))

    if args.cmd == "gen-token":
        print(secrets.token_urlsafe(32))
        return 0
    cfg = Config.load(args.env_file)

    if args.cmd == "agentline-webhook":
        from .agentline_admin import run
        return run(args, args.env_file)

    if args.cmd == "serve":
        from .server import serve
        serve(cfg)
        return 0

    db = Database(cfg.db_path)
    if args.cmd == "init-db":
        print(f"database {cfg.db_path} at schema version {schema_version(db.conn)}")
    elif args.cmd == "emit-test":
        from .delivery import enqueue_event, synthetic_sms
        data = synthetic_sms(cfg, sender=args.sender, body=args.body)
        res = enqueue_event(db, cfg, name="sms.received", data=data, source="synthetic",
                            provider_event_id=None, occurred_at=data["receivedAt"])
        print(json.dumps(res))
        if res["deliveries"] == 0:
            print("warning: no active subscription matched; nothing will be delivered", file=sys.stderr)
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


if __name__ == "__main__":
    sys.exit(main())
