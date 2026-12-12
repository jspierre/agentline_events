"""Hang-up requests (now only for calls from Drop contacts; the hang-up-everyone policy and its settings were
removed in v0.15.3 because AgentLine's hang-up endpoint did not disconnect callers)."""
import tempfile
import time
import unittest
from unittest import mock

from agentline_bridge import call_policy
from agentline_bridge import settings as S
from tests.test_agentline_webhook import Receiver
from tests.helpers import make_config


def call_env(eid="evt_call_1", call_id="call_abcdef123456", direction="inbound"):
    return {"event_type": "call.received", "event": "call.received", "event_id": eid, "agent_id": "agt_test",
            "account_id": "acct_1", "call_id": call_id, "number": "+12105550000", "from": "+15045550123",
            "direction": direction, "is_owner_call": False, "created_at": "2026-12-12T07:13:32Z"}


class HangUp(unittest.TestCase):
    def setUp(self):
        from agentline_bridge.db import Database
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(self.tmp.name, agentline_api_key="al_live_test")
        self.db = Database(self.cfg.db_url)
        from tests.helpers import reset_database
        if self.cfg.database_url:
            reset_database(self.db)
        self.calls, self.status = [], []
        self.sleep = mock.patch("agentline_bridge.call_policy.time.sleep")
        self.sleep.start()

    def tearDown(self):
        self.sleep.stop()
        self.tmp.cleanup()

    def sender(self, cfg, call_id):
        self.calls.append(call_id)
        return self.status.pop(0) if self.status else 200

    def test_retry_then_success(self):
        self.status = [503, 200]
        out = call_policy.hang_up(self.cfg, self.db, "call_abcdef123456", "+15045550123", time.time(), self.sender)
        self.assertEqual((out, len(self.calls)), ("hung_up", 2))

    def test_no_retry_on_404_and_gives_up_after_three(self):
        self.status = [404]
        self.assertEqual(call_policy.hang_up(self.cfg, self.db, "call_x1234", None, time.time(), self.sender),
                         "failed")
        self.assertEqual(len(self.calls), 1)
        self.calls, self.status = [], [503] * 10
        call_policy.hang_up(self.cfg, self.db, "call_y1234", None, time.time(), self.sender)
        self.assertEqual(len(self.calls), call_policy.ATTEMPTS)
        rows = self.db.query("SELECT outcome, attempts FROM call_hangups ORDER BY id")
        self.assertEqual([(r["outcome"], r["attempts"]) for r in rows], [("failed", 1), ("failed", 3)])


class OrdinaryCalls(Receiver):
    def test_inbound_call_is_not_hung_up(self):
        with mock.patch("agentline_bridge.call_policy.hang_up") as hang:
            s, _ = self.post(call_env())
        self.assertEqual(s, 200)
        hang.assert_not_called()
        self.assertEqual(self.bridge.app.db.one("SELECT COUNT(*) c FROM events")["c"], 1)

    def test_retired_settings_gone(self):
        for name in ("hangup_inbound_calls", "hangup_attempts", "hangup_timeout_s", "log_message_bodies"):
            self.assertNotIn(name, S.BY_NAME)
            self.assertFalse(hasattr(self.cfg, name), name)


del Receiver  # don't rerun the base class tests from this module

if __name__ == "__main__":
    unittest.main()
