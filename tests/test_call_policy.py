import json
import tempfile
import time
import unittest
from unittest import mock

from agentline_bridge import call_policy
from tests.test_agentline_webhook import Receiver, SECRET
from tests.helpers import make_config


def call_env(eid="evt_call_1", call_id="call_abcdef123456", direction="inbound"):
    return {"event_type": "call.received", "event": "call.received", "event_id": eid, "agent_id": "agt_test",
            "account_id": "acct_1", "call_id": call_id, "number": "+12105550000", "from": "+15045550123",
            "direction": direction, "is_owner_call": False, "created_at": "2026-12-12T07:13:32Z"}


class HangupPolicy(Receiver):
    def setUp(self):
        super().setUp()
        self.cfg.hangup_inbound_calls = "all"
        self.cfg.agentline_api_key = "al_live_test"
        self.calls = []
        self.status = [200]

        def fake_sender(cfg, call_id):
            self.calls.append(call_id)
            return self.status.pop(0) if self.status else 200
        # run synchronously with the fake sender
        self.p = mock.patch("agentline_bridge.agentline.hang_up_async",
                            side_effect=lambda cfg, db, cid, caller:
                            call_policy.hang_up(cfg, db, cid, caller, time.time(), sender=fake_sender))
        self.p.start()
        self.sleep = mock.patch("agentline_bridge.call_policy.time.sleep")
        self.sleep.start()

    def tearDown(self):
        self.p.stop()
        self.sleep.stop()
        super().tearDown()

    def test_inbound_call_hung_up_and_not_forwarded(self):
        s, b = self.post(call_env())
        self.assertEqual(s, 200)
        self.assertEqual(self.calls, ["call_abcdef123456"])
        row = self.bridge.app.db.one("SELECT * FROM call_hangups")
        self.assertEqual((row["outcome"], row["http_status"], row["attempts"]), ("hung_up", 200, 1))
        self.assertEqual(self.bridge.app.db.one("SELECT COUNT(*) c FROM events")["c"], 0)

    def test_duplicate_webhook_hangs_up_once(self):
        self.post(call_env())
        s, b = self.post(call_env())
        self.assertEqual((s, b["duplicate"]), (200, True))
        self.assertEqual(len(self.calls), 1)

    def test_outbound_not_hung_up(self):
        self.post(call_env(direction="outbound"))
        self.assertEqual(self.calls, [])

    def test_retry_then_success_and_no_retry_on_404(self):
        self.status = [503, 200]
        self.post(call_env())
        self.assertEqual(len(self.calls), 2)
        self.status = [404]
        self.post(call_env(eid="evt_call_2", call_id="call_zzzzzz999"))
        rows = self.bridge.app.db.query("SELECT outcome, attempts FROM call_hangups ORDER BY id")
        self.assertEqual([(r["outcome"], r["attempts"]) for r in rows], [("hung_up", 2), ("failed", 1)])

    def test_policy_off_forwards_normally(self):
        self.cfg.hangup_inbound_calls = "off"
        self.post(call_env())
        self.assertEqual(self.calls, [])
        self.assertEqual(self.bridge.app.db.one("SELECT COUNT(*) c FROM events")["c"], 1)


class Validation(unittest.TestCase):
    def test_needs_api_key(self):
        cfg = make_config(tempfile.mkdtemp(), hangup_inbound_calls="all", agentline_api_key="")
        self.assertTrue(any("API_KEY" in p for p in cfg.validate_for_serving()))
        cfg.hangup_inbound_calls = "maybe"
        self.assertTrue(any("'off' or 'all'" in p for p in cfg.validate_for_serving()))

    def test_bad_call_id_ignored(self):
        cfg = make_config(tempfile.mkdtemp(), hangup_inbound_calls="all")
        self.assertFalse(call_policy.should_hang_up(cfg, {"callId": "../../v1/agents", "direction": "inbound"}))


del Receiver  # don't rerun the base class tests from this module

if __name__ == "__main__":
    unittest.main()
