"""Durable outbox: accept events, fan out to matching subscriptions, and
deliver them with signed POSTs, retries with exponential backoff, and a
dead-letter state for permanent failures."""

from __future__ import annotations

import json
import logging
import random
import secrets
import threading
import time

from sqlalchemy.exc import IntegrityError

from . import events as ev
from . import signing
from .config import Config
from .db import Database
from .logutil import url_host
from .netguard import CallbackRejected, SafeTransport
from .subscriptions import iso, renew_leases

log = logging.getLogger("bridge")

NO_RETRY_STATUSES = {410, 413}  # per OpenAI MCP Events page


def _matches(sub_args: dict, data: dict, cfg: Config) -> bool:
    want = sub_args.get("agentId") or cfg.agentline_agent_id
    return not want or data.get("agentId") == want


def _fill_names(cfg: Config, obj):
    """Gateway-written text in events names people with {owner}/{assistant}/{voice} placeholders."""
    if isinstance(obj, str):
        return cfg.name(obj) if "{" in obj else obj
    if isinstance(obj, list):
        return [_fill_names(cfg, x) for x in obj]
    if isinstance(obj, dict):
        return {k: _fill_names(cfg, v) for k, v in obj.items()}
    return obj


def enqueue_event(db: Database, cfg: Config, *, name: str, data: dict, source: str,
                  provider_event_id: str | None, occurred_at: str) -> dict:
    """Durably store an event and its deliveries in one transaction.

    Returns {"eventId", "duplicate", "deliveries"}. Only after this returns
    may a provider webhook be acknowledged.
    """
    data = _fill_names(cfg, data)
    if name not in ev.CATALOG:
        raise ValueError(f"unknown event {name}")
    now = int(time.time())
    try:
        return _enqueue(db, cfg, name, data, source, provider_event_id, occurred_at, now)
    except IntegrityError:
        # A concurrent retry of the same provider event committed first.
        row = db.one("SELECT event_id FROM events WHERE source=? AND provider_event_id=?", (source, provider_event_id))
        if row:
            return {"eventId": row["event_id"], "duplicate": True, "deliveries": 0}
        raise


def _enqueue(db, cfg, name, data, source, provider_event_id, occurred_at, now) -> dict:
    with db.transaction() as c:
        if provider_event_id:
            row = c.execute("SELECT event_id FROM events WHERE source=? AND provider_event_id=?",
                            (source, provider_event_id)).fetchone()
            if row:
                return {"eventId": row["event_id"], "duplicate": True, "deliveries": 0}
        event_id = "evt_" + secrets.token_hex(16)
        c.execute("INSERT INTO events(event_id,source,provider_event_id,name,occurred_at,data_json,received_at)"
                  " VALUES (?,?,?,?,?,?,?)",
                  (event_id, source, provider_event_id, name, occurred_at, ev.canonical_json(data), now))
        body = json.dumps({"eventId": event_id, "name": name, "timestamp": occurred_at,
                           "data": data, "cursor": None},
                          separators=(",", ":"), ensure_ascii=False).encode()
        if len(body) > 256 * 1024:
            raise ValueError("event body exceeds 256 KiB")
        n = 0
        for sub in c.execute("SELECT id, arguments_json FROM subscriptions WHERE name=? AND status='active' "
                             "AND (expires_at IS NULL OR expires_at > ?)", (name, now)).fetchall():
            if _matches(json.loads(sub["arguments_json"]), data, cfg):
                c.execute("INSERT INTO deliveries(event_id,subscription_id,body,next_attempt_at,created_at)"
                          " VALUES (?,?,?,?,?)", (event_id, sub["id"], body, now, now))
                n += 1
    log.info("event accepted id=%s name=%s source=%s deliveries=%d", event_id, name, source, n)
    return {"eventId": event_id, "duplicate": False, "deliveries": n}


class DeliveryWorker:
    def __init__(self, cfg: Config, db: Database, transport: SafeTransport):
        self.cfg, self.db, self.transport = cfg, db, transport
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self.last_loop = 0.0
        self._last_cleanup = 0.0

    def backoff(self, attempts: int) -> float:
        d = min(self.cfg.backoff_base_s * (2 ** max(attempts - 1, 0)), self.cfg.backoff_max_s)
        return d * random.uniform(0.8, 1.2)

    def _secrets(self, sub, now: int) -> list[str]:
        out = [sub["secret"]]
        if sub["prev_secret"] and (sub["prev_secret_until"] or 0) > now:
            out.append(sub["prev_secret"])
        return out

    def deliver_one(self, d) -> str:
        """Attempt one delivery row. Returns the new status."""
        now = int(time.time())
        sub = self.db.one("SELECT * FROM subscriptions WHERE id=?", (d["subscription_id"],))
        if sub is None or sub["status"] != "active" or (sub["expires_at"] and sub["expires_at"] <= now):
            self.db.execute("UPDATE deliveries SET status='cancelled', last_error='subscription inactive' "
                            "WHERE id=?", (d["id"],))
            return "cancelled"
        body = bytes(d["body"])
        headers = {
            "Content-Type": "application/json",
            "webhook-id": d["event_id"],
            "webhook-timestamp": str(now),
            "webhook-signature": signing.signature_header(self._secrets(sub, now), d["event_id"], now, body),
            "X-MCP-Subscription-Id": sub["id"],
            "User-Agent": "agentline-events-bridge",
        }
        attempts = d["attempts"] + 1
        status_code, err = None, None
        t0 = time.monotonic()
        try:
            resp = self.transport.post(sub["url"], headers, body)
            status_code = resp.status
        except CallbackRejected as e:
            err = e.reason
        ms = int((time.monotonic() - t0) * 1000)
        if status_code is not None and 200 <= status_code < 300:
            with self.db.transaction() as c:
                c.execute("UPDATE deliveries SET status='delivered', attempts=?, last_status=?, last_error=NULL,"
                          " delivered_at=? WHERE id=?", (attempts, status_code, now, d["id"]))
                c.execute("UPDATE subscriptions SET last_delivery_at=?, last_error=NULL, failed_since=NULL "
                          "WHERE id=?", (now, sub["id"]))
            log.info("delivered event=%s sub=%s status=%s attempt=%d ms=%d",
                     d["event_id"], sub["id"], status_code, attempts, ms)
            try:
                renew_leases(self.db, sub["id"])         # ChatGPT took it, so this connection is alive
            except Exception:
                log.exception("renewing a subscription lease failed")
            return "delivered"
        err = err or f"http_{status_code}"
        permanent = status_code in NO_RETRY_STATUSES or attempts >= self.cfg.max_attempts
        with self.db.transaction() as c:
            if permanent:
                c.execute("UPDATE deliveries SET status='dead', attempts=?, last_status=?, last_error=? WHERE id=?",
                          (attempts, status_code, err, d["id"]))
            else:
                c.execute("UPDATE deliveries SET attempts=?, last_status=?, last_error=?, next_attempt_at=? "
                          "WHERE id=?", (attempts, status_code, err, now + int(self.backoff(attempts)), d["id"]))
            c.execute("UPDATE subscriptions SET last_error=?, failed_since=COALESCE(failed_since, ?) WHERE id=?",
                      (err, now, sub["id"]))
        log.warning("delivery %s event=%s sub=%s host=%s error=%s attempt=%d",
                    "DEAD-LETTERED" if permanent else "failed, will retry",
                    d["event_id"], sub["id"], url_host(sub["url"]), err, attempts)
        return "dead" if permanent else "pending"

    def run_once(self) -> int:
        now = int(time.time())
        due = self.db.query("SELECT * FROM deliveries WHERE status='pending' AND next_attempt_at<=? "
                            "ORDER BY id LIMIT 50", (now,))
        for d in due:
            if self.stop.is_set():
                break
            try:
                self.deliver_one(d)
            except Exception:
                log.exception("unexpected error delivering row %s", d["id"])
        if time.time() - self._last_cleanup > 600:
            self.cleanup()
        return len(due)

    def cleanup(self) -> dict:
        now = int(time.time())
        self._last_cleanup = time.time()
        cutoff = now - self.cfg.event_retention_days * 86400
        # What was said to people is the CRM's record and has its own, longer time (John, 2026-12-28).
        talk = now - self.cfg.conversation_keep_days * 86400
        said = "('sms.received','call.completed')"
        with self.db.transaction() as c:
            exp = c.execute("UPDATE subscriptions SET status='expired' WHERE status='active' "
                            "AND expires_at IS NOT NULL AND expires_at<=?", (now,)).rowcount
            canc = c.execute("UPDATE deliveries SET status='cancelled', last_error='subscription inactive' "
                             "WHERE status='pending' AND subscription_id IN "
                             "(SELECT id FROM subscriptions WHERE status<>'active')").rowcount
            c.execute("UPDATE subscriptions SET prev_secret=NULL, prev_secret_until=NULL "
                      "WHERE prev_secret_until IS NOT NULL AND prev_secret_until<=?", (now,))
            c.execute("DELETE FROM verifications WHERE verified_at<?", (now - self.cfg.verification_cache_s,))
            old = [r[0] for r in c.execute(
                f"SELECT event_id FROM events WHERE ((received_at<? AND name NOT IN {said}) OR (received_at<? AND name IN "
                f"{said})) AND event_id NOT IN (SELECT event_id FROM deliveries WHERE status='pending')",
                (cutoff, talk)).fetchall()]
            for eid in old:
                c.execute("DELETE FROM deliveries WHERE event_id=?", (eid,))
                c.execute("DELETE FROM events WHERE event_id=?", (eid,))
            c.execute("DELETE FROM deliveries WHERE status<>'pending' AND created_at<?", (cutoff,))
            c.execute("DELETE FROM crm_calls WHERE at<?", (talk,))
            c.execute("DELETE FROM webhook_receipts WHERE received_at<?", (cutoff,))
            c.execute("DELETE FROM call_hangups WHERE received_at<?", (cutoff,))
            c.execute("DELETE FROM call_questions WHERE created_at<?", (cutoff,))
            c.execute("DELETE FROM email_outbox WHERE status<>'pending' AND created_at<?", (cutoff,))
            c.execute("DELETE FROM sms_outbox WHERE status<>'pending' AND ((created_at<? AND kind<>'dante') OR (created_at<? "
                      "AND kind='dante'))", (cutoff, talk))
            c.execute("DELETE FROM held_messages WHERE (released_at IS NOT NULL OR discarded_at IS NOT NULL) "
                      "AND created_at<?", (cutoff,))
            # Outgoing calls hold the assistant's notes for the call: finished ones are kept as long as conversations.
            done = "('done','declined','expired','refused','canceled','failed')"
            c.execute("DELETE FROM outgoing_call_tries WHERE outgoing_call_id IN (SELECT id FROM outgoing_calls "
                      f"WHERE status IN {done} AND updated_at<?)", (talk,))
            c.execute(f"DELETE FROM outgoing_calls WHERE status IN {done} AND updated_at<?", (talk,))
            c.execute("DELETE FROM oauth_codes WHERE expires_at<?", (now - 3600,))
            c.execute("DELETE FROM oauth_tokens WHERE expires_at<?", (now - 86400,))
            gone = c.execute("DELETE FROM subscriptions WHERE status<>'active' AND refreshed_at<? AND id NOT IN "
                             "(SELECT subscription_id FROM deliveries)", (cutoff,)).rowcount
        result = {"expired": exp, "cancelled": canc, "events_pruned": len(old), "subscriptions_pruned": gone}
        if any(result.values()):
            log.info("cleanup %s", result)
        return result

    def _loop(self):
        log.info("delivery worker started")
        while not self.stop.is_set():
            self.last_loop = time.time()
            try:
                self.run_once()
            except Exception:
                log.exception("delivery loop error")
            self.wake.wait(1.0)
            self.wake.clear()
        log.info("delivery worker stopped")

    def start(self):
        self.thread = threading.Thread(target=self._loop, name="delivery", daemon=True)
        self.thread.start()

    def alive(self) -> bool:
        return bool(self.thread and self.thread.is_alive() and time.time() - self.last_loop < 60)


def synthetic_sms(cfg: Config, *, sender: str, body: str) -> dict:
    now = time.time()
    return {
        "messageId": "msg_synthetic_" + secrets.token_hex(8),
        "providerEventId": None,
        "agentId": cfg.agentline_agent_id or "agt_synthetic",
        "conversationId": None,
        "from": sender,
        "to": cfg.agentline_number or "+10000000000",
        "body": body,
        "mediaUrls": [],
        "receivedAt": iso(now),
        "synthetic": True,
    }
