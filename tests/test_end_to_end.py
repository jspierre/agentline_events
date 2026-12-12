"""Full protocol run over real sockets: a fake ChatGPT client talks to the
bridge, subscribes with a fake ChatGPT callback, and receives signed events."""

import json
import tempfile
import time
import unittest

from agentline_bridge.delivery import enqueue_event, synthetic_sms
from tests.helpers import BridgeUnderTest, FakeChatGPTReceiver, new_secret, post_json, make_config


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(self.tmp.name)
        self.bridge = BridgeUnderTest(self.cfg)
        self.secret = new_secret()
        self.rx = FakeChatGPTReceiver(self.secret)

    def tearDown(self):
        self.bridge.close()
        self.rx.close()
        self.tmp.cleanup()

    def subscribe(self, args=None, secret=None, **extra):
        p = {"name": "sms.received", "arguments": args or {},
             "delivery": {"mode": "webhook", "url": self.rx.url, "secret": secret or self.secret},
             "cursor": None, **extra}
        return self.bridge.rpc("events/subscribe", p)

    def emit(self, provider_id=None, body="hello"):
        data = synthetic_sms(self.cfg, sender="+15045550123", body=body)
        return enqueue_event(self.bridge.app.db, self.cfg, name="sms.received", data=data,
                             source="synthetic" if not provider_id else "agentline",
                             provider_event_id=provider_id, occurred_at=data["receivedAt"])

    # 1-2: connect, negotiate, discover
    def test_initialize_and_list(self):
        s, r = self.bridge.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                              "clientInfo": {"name": "test", "version": "1"}})
        self.assertEqual(s, 200)
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("events", r["result"]["capabilities"])
        s, _, _ = post_json(self.bridge.mcp_url, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(s, 202)
        _, r = self.bridge.rpc("events/list", {})
        ev = r["result"]["events"][0]
        self.assertEqual(ev["name"], "sms.received")
        self.assertEqual(ev["delivery"], ["webhook"])
        for k in ("description", "inputSchema", "payloadSchema"):
            self.assertIn(k, ev)
        _, r = self.bridge.rpc("tools/list", {})
        self.assertEqual(r["result"]["tools"][0]["name"], "bridge_status")

    # 3-5: subscribe (with verification), deliver a signed event
    def test_subscribe_and_deliver(self):
        _, r = self.subscribe()
        res = r["result"]
        self.assertTrue(res["id"].startswith("sub_"))
        self.assertIsNotNone(res["refreshBefore"])
        self.assertIsNone(res["cursor"])
        self.assertFalse(res["truncated"])
        self.assertEqual(self.rx.verifications, 1)
        out = self.emit(body="Test message")
        self.assertEqual(out["deliveries"], 1)
        self.bridge.app.worker.run_once()
        self.assertEqual(len(self.rx.events), 1)
        hdrs, msg = self.rx.events[0]
        self.assertEqual(msg["name"], "sms.received")
        self.assertEqual(msg["eventId"], out["eventId"])
        self.assertEqual(hdrs["webhook-id"], out["eventId"])
        self.assertEqual(hdrs["X-MCP-Subscription-Id"], res["id"])
        self.assertEqual(msg["data"]["body"], "Test message")
        self.assertTrue(msg["data"]["synthetic"])
        for k in ("eventId", "name", "timestamp", "data", "cursor"):
            self.assertIn(k, msg)

    def test_subscribe_is_idempotent_and_refresh_reuses_verification(self):
        _, a = self.subscribe()
        _, b = self.subscribe(args={})
        self.assertEqual(a["result"]["id"], b["result"]["id"])
        self.assertEqual(self.rx.verifications, 1)
        self.emit()
        self.bridge.app.worker.run_once()
        self.assertEqual(len(self.rx.events), 1)  # one subscription, one delivery

    def test_ttl(self):
        _, r = self.subscribe(ttlMs=3600_000)
        rb = r["result"]["refreshBefore"]
        from datetime import datetime
        t = datetime.fromisoformat(rb.replace("Z", "+00:00")).timestamp()
        self.assertAlmostEqual(t - time.time(), 3600, delta=5)
        _, r = self.subscribe(ttlMs=None)  # infinite request is clamped, never null
        self.assertIsNotNone(r["result"]["refreshBefore"])

    def test_verification_failure(self):
        self.rx.fail_verification = True
        _, r = self.subscribe()
        self.assertEqual(r["error"]["code"], -32015)
        self.assertEqual(r["error"]["data"]["reason"], "challenge_failed")

    def test_bad_params(self):
        _, r = self.bridge.rpc("events/subscribe", {"name": "nope", "arguments": {},
                                                    "delivery": {"url": self.rx.url, "secret": self.secret}})
        self.assertEqual(r["error"]["code"], -32023)
        _, r = self.subscribe(secret="whsec_short")
        self.assertEqual(r["error"]["code"], -32602)
        _, r = self.subscribe(args={"agentId": "agt_other"})
        self.assertEqual(r["error"]["code"], -32024)
        _, r = self.subscribe(args={"bogus": 1})
        self.assertEqual(r["error"]["code"], -32602)

    def test_unsubscribe_stops_delivery(self):
        self.subscribe()
        self.emit()
        _, r = self.bridge.rpc("events/unsubscribe", {"name": "sms.received", "arguments": {},
                                                      "delivery": {"mode": "webhook", "url": self.rx.url}})
        self.assertEqual(r["result"], {})
        self.bridge.app.worker.run_once()
        self.assertEqual(self.rx.events, [])
        _, r = self.bridge.rpc("events/unsubscribe", {"name": "sms.received", "arguments": {},
                                                      "delivery": {"url": self.rx.url}})
        self.assertEqual(r["result"], {})  # idempotent

    def test_retry_then_success(self):
        self.subscribe()
        self.rx.responses = [500, 429]
        self.emit()
        w = self.bridge.app.worker
        for _ in range(3):
            w.run_once()
        self.assertEqual(len(self.rx.events), 1)
        row = self.bridge.app.db.one("SELECT * FROM deliveries")
        self.assertEqual((row["status"], row["attempts"]), ("delivered", 3))
        ids = {h["webhook-id"] for h, b in self.rx.raw if b"verification" not in b}
        self.assertEqual(len(ids), 1)  # same webhook-id across retries

    def test_410_dead_letter_and_max_attempts(self):
        self.subscribe()
        self.rx.responses = [410]
        self.emit()
        self.bridge.app.worker.run_once()
        self.assertEqual(self.bridge.app.db.one("SELECT status FROM deliveries")["status"], "dead")
        self.cfg.max_attempts = 2
        self.rx.responses = [503, 503]
        self.emit()
        self.bridge.app.worker.run_once()
        self.bridge.app.worker.run_once()
        self.assertEqual(self.bridge.app.db.one("SELECT COUNT(*) c FROM deliveries WHERE status='dead'")["c"], 2)

    def test_dedup_by_provider_event_id(self):
        self.subscribe()
        a = self.emit(provider_id="evt_agentline_1")
        b = self.emit(provider_id="evt_agentline_1")
        self.assertFalse(a["duplicate"])
        self.assertTrue(b["duplicate"])
        self.assertEqual(a["eventId"], b["eventId"])
        self.bridge.app.worker.run_once()
        self.assertEqual(len(self.rx.events), 1)

    def test_secret_rotation_signs_with_both(self):
        self.subscribe()
        new = new_secret()
        self.subscribe(secret=new)
        self.rx.secrets = [new]
        self.emit()
        self.bridge.app.worker.run_once()
        hdrs, _ = self.rx.events[0]
        self.assertEqual(len(hdrs["webhook-signature"].split(" ")), 2)

    def test_persistence_across_restart(self):
        _, r = self.subscribe()
        self.emit()  # queued but not yet delivered
        self.bridge.close()
        self.bridge.app.db.close()
        self.bridge = BridgeUnderTest(self.cfg, reset=False)  # "restart" on the same database
        self.bridge.app.worker.run_once()
        self.assertEqual(len(self.rx.events), 1)
        rows = self.bridge.app.db.query("SELECT id, status FROM subscriptions")
        self.assertEqual([(x["id"], x["status"]) for x in rows], [(r["result"]["id"], "active")])

    def test_expiry_cleanup(self):
        self.subscribe(ttlMs=60_000)
        self.bridge.app.db.execute("UPDATE subscriptions SET expires_at=?", (int(time.time()) - 1,))
        self.emit()  # expired subscriptions get no deliveries
        res = self.bridge.app.worker.cleanup()
        self.assertEqual(res["expired"], 1)
        self.bridge.app.worker.run_once()
        self.assertEqual(self.rx.events, [])

    def test_http_security(self):
        s, _, _ = post_json(self.bridge.base + "/mcp/" + "x" * 40, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(s, 404)
        s, _, h = post_json(self.bridge.base + "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(s, 401)  # G2: OAuth-protected endpoint points to its metadata
        self.assertIn("resource_metadata=", h.get("WWW-Authenticate", ""))
        s, _, _ = post_json(self.bridge.mcp_url, None, raw=b"x" * (300 * 1024))
        self.assertEqual(s, 413)
        s, r, _ = post_json(self.bridge.mcp_url, None, raw=b"{not json")
        self.assertEqual(r["error"]["code"], -32700)
        s, r = self.bridge.rpc("tools/call", {"name": "bridge_status", "arguments": {}})
        self.assertFalse(r["result"]["isError"])

    def test_rate_limit(self):
        self.bridge.app.limiter.per_minute = 3
        codes = [post_json(self.bridge.mcp_url, {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0] for _ in range(5)]
        self.assertEqual(codes[-1], 429)

    def test_health_ready(self):
        import urllib.error
        import urllib.request
        with urllib.request.urlopen(self.bridge.base + "/health") as r:
            self.assertEqual(json.loads(r.read())["status"], "ok")
        try:
            urllib.request.urlopen(self.bridge.base + "/ready")
            self.fail("ready without a worker heartbeat")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 503)
        from agentline_bridge.worker import heartbeat
        heartbeat(self.bridge.app.db)
        with urllib.request.urlopen(self.bridge.base + "/ready") as r:
            self.assertTrue(json.loads(r.read())["ready"])


class LogRedaction(unittest.TestCase):
    def test_redacts(self):
        import io
        import logging
        from agentline_bridge.logutil import setup
        log = setup()
        buf = io.StringIO()
        log.handlers[0].stream = buf
        log.info("secret whsec_AAAABBBBCCCC phone +15042501616 auth Bearer abc.def")
        out = buf.getvalue()
        self.assertNotIn("AAAABBBB", out)
        self.assertNotIn("5042501616", out)
        self.assertNotIn("abc.def", out)
        self.assertIn("***1616", out)


if __name__ == "__main__":
    unittest.main()
