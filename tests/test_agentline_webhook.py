import hashlib
import hmac
import json
import tempfile
import unittest
from unittest import mock

from agentline_bridge import agentline
from tests.helpers import BridgeUnderTest, FakeChatGPTReceiver, new_secret, make_config

import urllib.request
import urllib.error

SECRET = "alwh_testsecret_0123456789"


def sign(raw: bytes, secret=SECRET) -> str:
    return hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def sms_envelope(eid="evt_al_1", agent="agt_test", **payload):
    p = {"from_number": "+15045550123", "to_number": "+12105550000", "body": "hi Dante",
         "message_id": "msg_1", "conversation_id": "conv_1"}
    p.update(payload)
    return {"event_type": "sms.received", "event_id": eid, "agent_id": agent, "account_id": "acc_1",
            "created_at": "2026-12-12T07:00:00Z", "payload": p}


class Receiver(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(self.tmp.name, agentline_webhook_secret=SECRET, agentline_webhook_enabled=True)
        self.bridge = BridgeUnderTest(self.cfg)
        self.rx = FakeChatGPTReceiver(new_secret())
        self.bridge.rpc("events/subscribe", {"name": "sms.received", "arguments": {},
                                             "delivery": {"mode": "webhook", "url": self.rx.url,
                                                          "secret": self.rx.secret}})
        self.url = self.bridge.base + "/webhooks/agentline"
        # Since G4 only Active contacts' texts go straight to Dante (unknown senders wait for approval).
        from agentline_bridge import contacts
        contacts.create(self.bridge.app.db, {"name": "Test sender", "phones": ["+15045550123"]}, "admin:test")

    def tearDown(self):
        self.bridge.close()
        self.rx.close()
        self.tmp.cleanup()

    def post(self, env, sig=None, raw=None, header="X-Webhook-Signature"):
        raw = raw if raw is not None else json.dumps(env).encode()
        headers = {"Content-Type": "application/json", "X-AgentLine-Event": env.get("event_type", "") if env else ""}
        if sig is not False:
            headers[header] = sig if sig is not None else sign(raw)
        req = urllib.request.Request(self.url, data=raw, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_sms_forwarded_to_chatgpt(self):
        s, b = self.post(sms_envelope())
        self.assertEqual((s, b["duplicate"]), (200, False))
        self.bridge.app.worker.run_once()
        _, msg = self.rx.events[0]
        d = msg["data"]
        self.assertEqual(msg["name"], "sms.received")
        self.assertEqual((d["from"], d["to"], d["body"]), ("+15045550123", "+12105550000", "hi Dante"))
        self.assertEqual((d["messageId"], d["conversationId"], d["providerEventId"]), ("msg_1", "conv_1", "evt_al_1"))
        self.assertFalse(d["synthetic"])
        self.assertEqual(msg["timestamp"], "2026-12-12T07:00:00Z")

    def test_duplicate_webhook_not_redelivered(self):
        self.post(sms_envelope())
        s, b = self.post(sms_envelope())
        self.assertEqual((s, b["duplicate"]), (200, True))
        self.bridge.app.worker.run_once()
        self.assertEqual(len(self.rx.events), 1)

    def test_bad_and_missing_signature_rejected(self):
        self.assertEqual(self.post(sms_envelope(), sig="0" * 64)[0], 401)
        self.assertEqual(self.post(sms_envelope(), sig=False)[0], 401)
        self.assertEqual(self.post(sms_envelope(), sig=sign(b"other"))[0], 401)
        rows = self.bridge.app.db.query("SELECT outcome, raw_body FROM webhook_receipts")
        self.assertTrue(all(r["outcome"] == "rejected_signature" and r["raw_body"] is None for r in rows))
        self.assertEqual(self.bridge.app.db.one("SELECT COUNT(*) c FROM events")["c"], 0)

    def test_prefixed_signature_accepted(self):
        raw = json.dumps(sms_envelope()).encode()
        self.assertEqual(self.post(None, sig="sha256=" + sign(raw), raw=raw)[0], 200)

    def test_other_agent_ignored(self):
        s, b = self.post(sms_envelope(agent="agt_someone_else"))
        self.assertEqual((s, b.get("ignored")), (200, "agent"))
        self.assertEqual(self.bridge.app.db.one("SELECT COUNT(*) c FROM events")["c"], 0)

    def test_unforwarded_types_acknowledged(self):
        for t in ("webhook.test", "call.utterance", "call.busy"):
            s, _ = self.post({"event_type": t, "event_id": "e_" + t, "agent_id": "agt_test", "payload": {}})
            self.assertEqual(s, 200)
        self.assertEqual(self.bridge.app.db.one("SELECT COUNT(*) c FROM events")["c"], 0)
        raw = self.bridge.app.db.one("SELECT raw_body FROM webhook_receipts WHERE event_type='webhook.test'")
        self.assertIn("webhook.test", raw["raw_body"])

    def test_call_completed_forwarded(self):
        self.bridge.rpc("events/subscribe", {"name": "call.completed", "arguments": {},
                                             "delivery": {"mode": "webhook", "url": self.rx.url,
                                                          "secret": self.rx.secret}})
        env = {"event_type": "call.completed", "event_id": "evt_c1", "agent_id": "agt_test",
               "created_at": "2026-12-12T07:05:00Z",
               "payload": {"call_id": "call_9", "from_number": "+15045550123", "duration_seconds": 42,
                           "status": "completed",
                           "transcript": [{"role": "agent", "text": "Hi, this is Dante."},
                                          {"role": "user", "text": "Tell him Sam called."}]}}
        self.assertEqual(self.post(env)[0], 200)
        self.bridge.app.worker.run_once()
        _, msg = self.rx.events[0]
        self.assertEqual(msg["name"], "call.completed")
        self.assertEqual((msg["data"]["callId"], msg["data"]["durationSeconds"]), ("call_9", 42))
        self.assertEqual(msg["data"]["transcript"][1], {"role": "user", "text": "Tell him Sam called."})

    def test_transcript_cap(self):
        from agentline_bridge.agentline import _transcript, MAX_TRANSCRIPT_CHARS
        t = _transcript([{"role": "user", "text": "x" * 5000}, {"role": "user", "text": "y" * 5000}, "junk"])
        self.assertLessEqual(sum(len(x["text"]) for x in t), MAX_TRANSCRIPT_CHARS + 20)
        self.assertTrue(t[-1]["text"].endswith("[truncated]"))

    def test_not_acknowledged_if_storage_fails(self):
        with mock.patch("agentline_bridge.agentline.enqueue_event", side_effect=RuntimeError("disk full")):
            s, _ = self.post(sms_envelope(eid="evt_fail"))
        self.assertEqual(s, 500)
        self.assertEqual(self.post(sms_envelope(eid="evt_fail"))[0], 200)  # AgentLine's retry succeeds

    def test_disabled_route_is_404(self):
        self.bridge.app.cfg.agentline_webhook_enabled = False
        self.assertEqual(self.post(sms_envelope())[0], 404)

    def test_bad_json(self):
        self.assertEqual(self.post(None, raw=b"{nope")[0], 400)


class Translation(unittest.TestCase):
    def setUp(self):
        self.cfg = make_config(tempfile.mkdtemp())

    def test_tolerant_field_names(self):
        flat = {"event_type": "sms.received", "event_id": "e1", "agent_id": "agt_test",
                "from": "+1504", "to": "+1210", "text": "yo", "media": [{"url": "https://x/y.jpg"}],
                "created_at": 1765522800}
        name, d, ts = agentline.translate(flat, self.cfg)
        self.assertEqual((d["from"], d["to"], d["body"], d["mediaUrls"]), ("+1504", "+1210", "yo", ["https://x/y.jpg"]))
        self.assertTrue(ts.endswith("Z"))
        nested = {"event_type": "sms.received", "event_id": "e2", "payload": {"message": {"id": "m9", "body": "b"}}}
        _, d, _ = agentline.translate(nested, self.cfg)
        self.assertEqual((d["messageId"], d["body"]), ("m9", "b"))

    def test_flat_message_string_as_body(self):
        # Shape of AgentLine's real webhook.test envelope (2026-12-12): flat, text in "message".
        env = {"event_type": "sms.received", "event": "sms.received", "event_id": "evt_x", "agent_id": "agt_test",
               "account_id": "acct_1", "message": "hello there", "from": "+15045550123",
               "created_at": "2026-12-12T07:10:47.122907+00:00"}
        _, d, ts = agentline.translate(env, self.cfg)
        self.assertEqual((d["body"], d["from"]), ("hello there", "+15045550123"))
        self.assertEqual(ts, "2026-12-12T07:10:47.122907Z")

    def test_signature_helper(self):
        self.assertTrue(agentline.verify_signature("k", b"x", hmac.new(b"k", b"x", hashlib.sha256).hexdigest().upper()))
        self.assertFalse(agentline.verify_signature("", b"x", "abc"))


if __name__ == "__main__":
    unittest.main()
