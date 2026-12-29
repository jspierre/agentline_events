"""Subscription leases start again whenever the assistant uses the gateway (v0.39.2)."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from agentline_bridge import mcp
from agentline_bridge.config import Config
from agentline_bridge.db import Database
from agentline_bridge.delivery import DeliveryWorker
from agentline_bridge.subscriptions import SubscriptionManager, renew_leases
from tests.helpers import reset_database

DAY = 86400


class Leases(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        url = os.environ.get("BRIDGE_TEST_DATABASE_URL", "")
        self.cfg = Config(db_path=os.path.join(tmp.name, "b.db"), database_url=url)
        self.db = Database(self.cfg.db_url)
        if url:
            reset_database(self.db)
        self.now = int(time.time())
        self.mcp = mcp.McpHandler(self.cfg, self.db, SubscriptionManager(self.cfg, self.db, None))

    def add(self, sid, name="sms.received", args=None, age=10 * DAY, length=30 * DAY, status="active"):
        at = self.now - age
        self.db.execute("INSERT INTO subscriptions(id,principal,name,arguments_json,url,secret,created_at,refreshed_at,expires_at,status) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)", (sid, "owner", name, json.dumps(args or {}), "https://x.example/" + sid, "s", at, at, at + length, status))

    def left(self, sid):
        """Days left, rounded."""
        return round((self.db.one("SELECT expires_at e FROM subscriptions WHERE id=?", (sid,))["e"] - self.now) / DAY, 1)

    def ask(self, method, params=None):
        return self.mcp.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})

    def test_any_use_starts_every_lease_again_for_its_own_length(self):
        for method, params in (("tools/call", {"name": "bridge_status"}), ("tools/call", {"name": "nonsense"}), ("tools/list", {}), ("initialize", {})):
            with self.subTest(method):
                self.db.execute("DELETE FROM subscriptions")
                self.add("a"), self.add("b", "call.outgoing", age=2 * DAY, length=3 * DAY), self.add("c", "call.completed", age=29 * DAY)
                self.ask(method, params)
                self.assertEqual([self.left(x) for x in "abc"], [30, 3, 30])

    def test_the_assistant_sees_the_new_date(self):
        self.add("a")
        got = self.ask("tools/call", {"name": "bridge_status"})["result"]["structuredContent"]["activeSubscriptions"][0]
        self.assertGreater(got["refreshBefore"], time.strftime("%Y-%m-%d", time.gmtime(self.now + 28 * DAY)))

    def test_an_old_copy_still_lapses(self):
        self.add("old", args={"agentId": "agt_1"}, age=9 * DAY), self.add("new", age=1 * DAY), self.add("other", args={"from": "+15555550100"}, age=5 * DAY)
        renew_leases(self.db)
        self.assertEqual([self.left(x) for x in ("old", "new", "other")], [21, 30, 30])
        renew_leases(self.db, "old")                                       # not even when a delivery to it works
        self.assertEqual(self.left("old"), 21)

    def test_what_has_ended_stays_ended(self):
        self.add("late", age=31 * DAY), self.add("gone", "call.outgoing", status="unsubscribed"), self.add("off", "call.completed", status="cancelled")
        self.ask("tools/list")
        self.assertEqual([self.left(x) for x in ("late", "gone", "off")], [-1, 20, 20])

    def test_ending_a_subscription_renews_nothing(self):
        self.add("a")
        self.ask("events/unsubscribe", {})
        self.assertEqual(self.left("a"), 20)

    def test_written_at_most_once_an_hour(self):
        self.add("a", age=1800), self.add("b", "call.outgoing", age=3700)
        self.assertEqual((renew_leases(self.db), renew_leases(self.db)), (1, 0))

    def test_an_accepted_delivery_counts_and_a_failed_one_does_not(self):
        for status, left in ((200, 30), (500, 20)):
            self.db.execute("DELETE FROM deliveries")
            self.db.execute("DELETE FROM subscriptions")
            self.add("a"), self.add("b", "call.outgoing")
            worker = DeliveryWorker(self.cfg, self.db, mock.Mock(post=lambda *a: mock.Mock(status=status)))
            with mock.patch("agentline_bridge.signing.signature_header", return_value="x"):
                worker.deliver_one({"id": 1, "subscription_id": "a", "event_id": "e", "body": b"{}", "attempts": 0})
            self.assertEqual((self.left("a"), self.left("b")), (left, 20))

    def test_a_problem_here_never_blocks_the_assistant(self):
        with mock.patch("agentline_bridge.mcp.renew_leases", side_effect=RuntimeError("x")):
            self.assertIn("result", self.ask("tools/list"))


if __name__ == "__main__":
    unittest.main()
