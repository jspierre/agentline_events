"""events/subscribe and events/unsubscribe, with callback verification."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
from datetime import datetime, timezone

from . import events as ev
from . import signing
from .config import Config
from .db import Database
from .logutil import url_host
from .netguard import CallbackRejected, SafeTransport

log = logging.getLogger("bridge")

# JSON-RPC error codes. CallbackEndpointError uses -32015 as the OpenAI MCP
# Events page specifies (ChatGPT is our client). The upstream MCP draft has
# renumbered it to -32027; see docs/PLAN.md "Discrepancies".
INVALID_PARAMS = -32602
NOT_FOUND = -32023
FORBIDDEN = -32024
RESOURCE_EXHAUSTED = -32025
UNSUPPORTED = -32026
CALLBACK_ENDPOINT_ERROR = -32015


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def subscription_id(principal: str, url: str, name: str, args_canonical: str) -> str:
    h = hashlib.sha256("\x1f".join([principal, url, name, args_canonical]).encode()).hexdigest()
    return "sub_" + h[:32]


def renew_leases(db: Database, sub_id: str | None = None) -> int:
    """The assistant used the connection (or took a delivery, for one sub_id): its leases start again, each for the
    length it was granted (John, 2026-12-29: ChatGPT doesn't renew them itself, so they ended without it knowing).

    Only the newest subscription for each event and filter is renewed. ChatGPT often subscribes again at a new
    address without ending the old one; that one must still lapse, or each event would wake it twice. A lease that
    has already ended isn't brought back."""
    now, seen, n = int(time.time()), set(), 0
    for r in db.query("SELECT id, name, arguments_json, refreshed_at, expires_at FROM subscriptions WHERE status='active' "
                      "AND expires_at IS NOT NULL AND expires_at>? ORDER BY refreshed_at DESC, created_at DESC", (now,)):
        # agentId can only be this gateway's own agent, so with or without it is the same subscription.
        kind = (r["name"], ev.canonical_json({k: v for k, v in json.loads(r["arguments_json"]).items() if k != "agentId"}))
        if kind in seen:
            continue
        seen.add(kind)
        length = r["expires_at"] - r["refreshed_at"]
        if (sub_id and r["id"] != sub_id) or now - r["refreshed_at"] < min(3600, length // 10):
            continue                                     # renewed within the hour: no need to write it again
        n += db.execute("UPDATE subscriptions SET refreshed_at=?, expires_at=? WHERE id=? AND status='active' "
                        "AND refreshed_at=? AND expires_at=?",
                        (now, now + length, r["id"], r["refreshed_at"], r["expires_at"])).rowcount
    if n:
        log.info("subscription leases renewed: %d", n)
    return n


class SubscriptionManager:
    def __init__(self, cfg: Config, db: Database, transport: SafeTransport):
        self.cfg, self.db, self.transport = cfg, db, transport

    # -- helpers ---------------------------------------------------------
    def _parse_common(self, params: dict, need_secret: bool):
        if not isinstance(params, dict):
            raise RpcError(INVALID_PARAMS, "params must be an object")
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise RpcError(INVALID_PARAMS, "name is required")
        if name not in ev.CATALOG:
            raise RpcError(NOT_FOUND, f"unknown event: {name}", {"kind": "event"})
        args = params.get("arguments") or {}
        try:
            ev.validate_arguments(ev.CATALOG[name]["inputSchema"], args)
        except ev.ArgumentError as e:
            raise RpcError(INVALID_PARAMS, str(e))
        agent = args.get("agentId")
        if agent and self.cfg.agentline_agent_id and agent != self.cfg.agentline_agent_id:
            raise RpcError(FORBIDDEN, "this bridge does not serve that agentId")
        delivery = params.get("delivery")
        if not isinstance(delivery, dict):
            raise RpcError(INVALID_PARAMS, "delivery is required")
        mode = delivery.get("mode", "webhook")
        if mode != "webhook":
            raise RpcError(UNSUPPORTED, "only webhook delivery is supported",
                           {"feature": "deliveryMode", "value": mode})
        url = delivery.get("url")
        try:
            self.transport.validate(url)
        except CallbackRejected as e:
            raise RpcError(INVALID_PARAMS, f"invalid delivery.url ({e.reason})")
        secret = delivery.get("secret")
        if need_secret:
            try:
                signing.decode_secret(secret)
            except signing.InvalidSecret as e:
                raise RpcError(INVALID_PARAMS, f"invalid delivery.secret: {e}")
        return name, ev.canonical_json(args), url, secret

    def _verify_callback(self, sub_id: str, url: str, secret: str) -> None:
        now = int(time.time())
        url_hash = hashlib.sha256(url.encode()).hexdigest()
        row = self.db.one("SELECT verified_at FROM verifications WHERE principal=? AND url_hash=?",
                          (self.cfg.principal, url_hash))
        if row and now - row["verified_at"] < self.cfg.verification_cache_s:
            return
        challenge = secrets.token_urlsafe(32)
        body = json.dumps({"type": "verification", "challenge": challenge}, separators=(",", ":")).encode()
        msg_id = "msg_verification_" + secrets.token_hex(12)
        headers = {
            "Content-Type": "application/json",
            "webhook-id": msg_id,
            "webhook-timestamp": str(now),
            "webhook-signature": signing.signature_header([secret], msg_id, now, body),
            "X-MCP-Subscription-Id": sub_id,
            "User-Agent": "agentline-events-bridge",
        }
        try:
            resp = self.transport.post(url, headers, body)
        except CallbackRejected as e:
            log.warning("verification failed host=%s reason=%s", url_host(url), e.reason)
            raise RpcError(CALLBACK_ENDPOINT_ERROR, "CallbackEndpointError", {"reason": e.reason})
        ok = False
        if 200 <= resp.status < 300:
            try:
                got = json.loads(resp.body or b"{}").get("challenge")
                ok = isinstance(got, str) and hmac.compare_digest(got.encode(), challenge.encode())
            except (ValueError, AttributeError):
                ok = False
        if not ok:
            reason = "challenge_failed" if 200 <= resp.status < 300 else (
                "http_4xx" if resp.status < 500 else "http_5xx")
            log.warning("verification failed host=%s status=%s reason=%s", url_host(url), resp.status, reason)
            raise RpcError(CALLBACK_ENDPOINT_ERROR, "CallbackEndpointError", {"reason": reason})
        with self.db.transaction() as c:
            c.execute("DELETE FROM verifications WHERE principal=? AND url_hash=?", (self.cfg.principal, url_hash))
            c.execute("INSERT INTO verifications(principal,url_hash,url,verified_at) VALUES (?,?,?,?)",
                      (self.cfg.principal, url_hash, url, now))
        log.info("callback verified host=%s sub=%s", url_host(url), sub_id)

    def _grant(self, params: dict, now: int) -> int | None:
        if "ttlMs" in params and params["ttlMs"] is None:
            want = self.cfg.subscription_max_ttl_s  # we never grant infinite; clamp to max
        elif "ttlMs" in params:
            ttl = params["ttlMs"]
            if not isinstance(ttl, (int, float)) or ttl <= 0:
                raise RpcError(INVALID_PARAMS, "ttlMs must be a positive number or null")
            want = min(int(ttl / 1000), self.cfg.subscription_max_ttl_s)
            want = max(want, 60)
        else:
            want = self.cfg.subscription_default_ttl_s
        return now + want

    # -- protocol methods ------------------------------------------------
    def subscribe(self, params: dict) -> dict:
        name, args_c, url, secret = self._parse_common(params, need_secret=True)
        sub_id = subscription_id(self.cfg.principal, url, name, args_c)
        now = int(time.time())
        existing = self.db.one("SELECT * FROM subscriptions WHERE id=?", (sub_id,))
        if not (existing and existing["status"] == "active"):
            count = self.db.one(
                "SELECT COUNT(*) c FROM subscriptions WHERE principal=? AND status='active' AND id<>?",
                (self.cfg.principal, sub_id))["c"]
            if count >= self.cfg.max_subscriptions:
                raise RpcError(RESOURCE_EXHAUSTED, "too many subscriptions",
                               {"limit": "subscriptions", "max": self.cfg.max_subscriptions})
        self._verify_callback(sub_id, url, secret)
        expires = self._grant(params, now)
        with self.db.transaction() as c:
            row = c.execute("SELECT secret, status FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
            if row is None:
                c.execute(
                    "INSERT INTO subscriptions(id,principal,name,arguments_json,url,secret,created_at,"
                    "refreshed_at,expires_at,status) VALUES (?,?,?,?,?,?,?,?,?,'active')",
                    (sub_id, self.cfg.principal, name, args_c, url, secret, now, now, expires))
                action = "created"
            else:
                prev, prev_until = None, None
                if row["status"] == "active" and row["secret"] != secret:
                    prev, prev_until = row["secret"], now + self.cfg.secret_rotation_overlap_s
                if prev:
                    c.execute("UPDATE subscriptions SET secret=?, prev_secret=?, prev_secret_until=?, "
                              "refreshed_at=?, expires_at=?, status='active' WHERE id=?",
                              (secret, prev, prev_until, now, expires, sub_id))
                else:
                    c.execute("UPDATE subscriptions SET secret=?, refreshed_at=?, expires_at=?, "
                              "status='active' WHERE id=?", (secret, now, expires, sub_id))
                action = "refreshed" if row["status"] == "active" else "reactivated"
        log.info("subscription %s id=%s event=%s host=%s expires=%s", action, sub_id, name,
                 url_host(url), iso(expires) if expires else "never")
        return {"id": sub_id, "refreshBefore": iso(expires) if expires else None,
                "cursor": None, "truncated": False}

    def unsubscribe(self, params: dict) -> dict:
        name, args_c, url, _ = self._parse_common(params, need_secret=False)
        sub_id = subscription_id(self.cfg.principal, url, name, args_c)
        with self.db.transaction() as c:
            c.execute("UPDATE subscriptions SET status='unsubscribed' WHERE id=? AND status='active'", (sub_id,))
            c.execute("UPDATE deliveries SET status='cancelled' WHERE subscription_id=? AND status='pending'",
                      (sub_id,))
        log.info("subscription removed id=%s event=%s", sub_id, name)
        return {}
