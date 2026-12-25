"""G8 alerts: email John when something is wrong, once (repeated every alert_repeat_h while it lasts), and
again when it's resolved. Shown on the dashboard too.

Checks run in the worker every minute. The worker can't report its own death, so the web process runs a
small watchdog thread for that one, and sends that email directly (the worker normally sends email).
"""

from __future__ import annotations

import logging
import threading
import time
import urllib.request

from .config import Config
from .db import Database

log = logging.getLogger("bridge")

TITLES = {
    "worker_down": "The delivery worker has stopped",
    "web_down": "The web service isn't answering",
    "no_subscription": "{assistant} isn't subscribed to texts",
    "no_outgoing_subscription": "{assistant} isn't following outgoing calls",
    "deliveries_failing": "Events aren't reaching {assistant}",
    "texts_failing": "Texts are failing to send",
    "bad_signatures": "Webhooks with bad signatures",
    "balance_low": "AgentLine balance is low",
    "backup_failed": "The daily backup failed",
    "backup_stale": "No recent backup",
}


def recipient(cfg: Config) -> str:
    return cfg.alert_to


def active(db: Database) -> list:
    return db.query("SELECT * FROM alerts WHERE resolved_at IS NULL ORDER BY first_seen")


def _link(cfg: Config) -> str:
    return f"{cfg.public_base_url.rstrip('/')}/admin/"


def raise_alert(db: Database, cfg: Config, key: str, detail: str, direct: bool = False) -> bool:
    """Record the problem; email John if it's new or the repeat interval has passed. Returns True if emailed."""
    now = int(time.time())
    row = db.one("SELECT * FROM alerts WHERE akey=? AND resolved_at IS NULL", (key,))
    if row is None:
        db.execute("INSERT INTO alerts(akey, title, detail, first_seen, last_sent) VALUES (?,?,?,?,?)",
                   (key, cfg.name(TITLES.get(key, key)), detail[:2000], now, None))
        row = db.one("SELECT * FROM alerts WHERE akey=? AND resolved_at IS NULL", (key,))
        log.warning("alert raised: %s", key)
    else:
        db.execute("UPDATE alerts SET detail=? WHERE id=?", (detail[:2000], row["id"]))
    if not cfg.alerts_enabled or (row["last_sent"] and now - row["last_sent"] < cfg.alert_repeat_h * 3600):
        return False
    subject = f"[{cfg.app_name}] ALERT: {cfg.name(TITLES.get(key, key))}"
    body = f"{detail}\n\nSince: {time.strftime('%Y-%m-%d %H:%M', time.localtime(row['first_seen']))}\nDashboard: {_link(cfg)}\n"
    if not _send(db, cfg, f"alert:{key}:{row['id']}:{now // 3600}", subject, body, direct):
        return False
    db.execute("UPDATE alerts SET last_sent=? WHERE id=?", (now, row["id"]))
    return True


def resolve(db: Database, cfg: Config, key: str, direct: bool = False) -> bool:
    row = db.one("SELECT * FROM alerts WHERE akey=? AND resolved_at IS NULL", (key,))
    if row is None:
        return False
    now = int(time.time())
    db.execute("UPDATE alerts SET resolved_at=? WHERE id=?", (now, row["id"]))
    log.info("alert resolved: %s", key)
    if cfg.alerts_enabled and row["last_sent"]:
        _send(db, cfg, f"alert:{key}:{row['id']}:resolved", f"[{cfg.app_name}] Resolved: {row['title']}",
              f"This is working again.\n\nIt started {time.strftime('%Y-%m-%d %H:%M', time.localtime(row['first_seen']))}"
              f" and was resolved {time.strftime('%Y-%m-%d %H:%M', time.localtime(now))}.\n", direct)
    return True


def _send(db, cfg, key, subject, body, direct) -> bool:
    to = recipient(cfg)
    if not (cfg.smtp_configured and to):
        return False
    if direct:
        from .mailer import send_message
        try:
            send_message(cfg, to, subject, body)
            return True
        except Exception as e:
            log.warning("alert email failed: %s", type(e).__name__)
            return False
    from .mailer import queue
    return queue(db, dedup_key=key[:191], kind="alert", to_addr=to, subject=subject, body=body)


def _set(db, cfg, key, problem: str | None):
    if problem:
        raise_alert(db, cfg, key, problem)
    else:
        resolve(db, cfg, key)


class AlertChecker:
    """Run from the worker loop."""

    def __init__(self, cfg: Config, db: Database, backups=None):
        self.cfg, self.db, self.backups = cfg, db, backups
        self.next_run = 0.0
        self.started = time.time()
        self.web_failures = 0
        self.no_sub_since: float | None = None
        self.no_out_since: float | None = None

    def run_once(self, now: float | None = None) -> None:
        now = now or time.time()
        if now < self.next_run:
            return
        self.next_run = now + 60
        for check in (self.web, self.subscription, self.deliveries, self.texts, self.signatures, self.balance,
                      self.backup):
            try:
                check(now)
            except Exception:
                log.exception("alert check %s failed", check.__name__)

    def web(self, now):
        url = f"http://{self.cfg.bind_host}:{self.cfg.bind_port}/health"
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                ok = r.status == 200
        except Exception:
            ok = False
        self.web_failures = 0 if ok else self.web_failures + 1
        _set(self.db, self.cfg, "web_down", None if self.web_failures < 3 else
             "The web service hasn't answered its health check for 3 minutes. AgentLine's texts and calls, "
             "ChatGPT's connection and the admin panel may all be down. Try: systemctl restart "
             "dante-gateway-web.")

    def _has(self, name, now) -> bool:
        return bool(self.db.one("SELECT COUNT(*) c FROM subscriptions WHERE status='active' AND name=? AND "
                                "(expires_at IS NULL OR expires_at>?)", (name, int(now)))["c"])

    def _gone_long(self, since, now) -> bool:
        return since is not None and now - since >= self.cfg.alert_no_subscription_min * 60

    def subscription(self, now):
        if self._has("sms.received", now):
            self.no_sub_since = None
        elif self.no_sub_since is None:
            self.no_sub_since = now
        _set(self.db, self.cfg, "no_subscription", None if not self._gone_long(self.no_sub_since, now) else
             f"{self.cfg.assistant_name} has no active subscription to incoming texts, so it isn't woken when "
             f"someone texts. Ask {self.cfg.assistant_name} in ChatGPT to subscribe to sms.received again "
             f"(through this gateway's connector).")
        # Outgoing calls: only once {assistant} has used them (subscribed before, or placed a call), so a
        # gateway that never makes calls isn't nagged.
        uses = self.db.one("SELECT 1 x FROM subscriptions WHERE name='call.outgoing' LIMIT 1") or \
            self.db.one("SELECT 1 x FROM outgoing_calls LIMIT 1")
        if not uses or self._has("call.outgoing", now):
            self.no_out_since = None
        elif self.no_out_since is None:
            self.no_out_since = now
        _set(self.db, self.cfg, "no_outgoing_subscription", None if not self._gone_long(self.no_out_since, now) else
             f"{self.cfg.assistant_name} has no active subscription to outgoing calls (call.outgoing), so it "
             f"isn't told when a call it placed is answered, finished or declined. Ask "
             f"{self.cfg.assistant_name} in ChatGPT to subscribe to call.outgoing again (through this gateway's "
             f"connector).")

    def deliveries(self, now):
        stuck = self.db.one("SELECT COUNT(*) c FROM deliveries WHERE status='pending' AND created_at<? AND attempts>=3",
                            (int(now) - self.cfg.alert_delivery_stuck_min * 60,))["c"]
        dead = self.db.one("SELECT COUNT(*) c FROM deliveries WHERE status='dead' AND created_at>?",
                           (int(now) - 3600,))["c"]
        _set(self.db, self.cfg, "deliveries_failing", None if not (stuck or dead) else
             f"Events for {self.cfg.assistant_name} are failing: {stuck} still retrying after {self.cfg.alert_delivery_stuck_min} "
             f"minutes, {dead} given up in the last hour. See the Deliveries page.")

    def texts(self, now):
        n = self.db.one("SELECT COUNT(*) c FROM sms_outbox WHERE status IN ('failed','dead') AND created_at>? "
                        "AND (http_status IS NULL OR http_status<>409)", (int(now) - 3600,))["c"]
        _set(self.db, self.cfg, "texts_failing", None if not n else
             f"{n} text(s) failed to send in the last hour (not counting people who opted out). See the Texts page.")

    def signatures(self, now):
        n = self.db.one("SELECT COUNT(*) c FROM webhook_receipts WHERE outcome='rejected_signature' AND received_at>?",
                        (int(now) - 3600,))["c"]
        _set(self.db, self.cfg, "bad_signatures", None if n < self.cfg.alert_bad_signatures_per_hour else
             f"{n} webhook requests with a bad signature in the last hour. Either someone is probing the "
             f"webhook address, or AgentLine's signing secret changed (then real texts and calls are being "
             f"refused). See the AgentLine page.")

    def balance(self, now):
        from . import billing
        a = billing.account(self.cfg)
        if not a.get("ok"):
            return  # unknown: neither raise nor resolve
        d = a["data"]
        _set(self.db, self.cfg, "balance_low", None if not d.get("low") else
             f"The AgentLine balance is ${d['balance']:.2f}, below ${self.cfg.balance_warn_below:.2f}. Texts and "
             f"calls stop when it runs out. Top up: {self.cfg.agentline_dashboard_url}")

    def backup(self, now):
        if not self.cfg.backup_enabled:
            for k in ("backup_failed", "backup_stale"):
                resolve(self.db, self.cfg, k)
            return
        err = self.backups.last_error if self.backups else None
        _set(self.db, self.cfg, "backup_failed", None if not err else f"The daily backup failed: {err}")
        from .backup import list_backups
        newest = list_backups(self.cfg)
        age_h = (now - newest[0]["mtime"]) / 3600 if newest else None
        stale = (age_h is not None and age_h > 30) or (age_h is None and now - self.started > 30 * 3600)
        _set(self.db, self.cfg, "backup_stale", None if not stale else
             ("No backup in the last 30 hours." if age_h is not None else "No backup has been made yet."))


def start_watchdog(cfg: Config, db: Database) -> threading.Thread:
    """Web process: alert if the worker's heartbeat stops (the worker can't report that itself)."""
    def loop():
        down_since = None
        while True:
            time.sleep(60)
            try:
                from . import settings as settings_mod
                settings_mod.refresh(cfg, db)
                row = db.one("SELECT beat_at FROM worker_heartbeat WHERE name='delivery'")
                stale = not row or time.time() - row["beat_at"] > 120
                if stale:
                    down_since = down_since or time.time()
                    if time.time() - down_since >= 180:
                        raise_alert(db, cfg, "worker_down",
                                    "The delivery worker hasn't checked in for 3 minutes. Events, texts, emails and "
                                    "backups are not being processed. Try: systemctl restart dante-gateway-worker.",
                                    direct=True)
                else:
                    down_since = None
                    resolve(db, cfg, "worker_down", direct=True)
            except Exception:
                log.exception("watchdog check failed")
    t = threading.Thread(target=loop, name="worker-watchdog", daemon=True)
    t.start()
    return t
