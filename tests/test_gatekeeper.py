"""G4: contact status, keywords, approvals (text and panel), held messages and send_sms."""

import json
import re
import tempfile
import time
import unittest
from unittest import mock

import pyotp

from agentline_bridge import agentline, auth, contacts as C, gatekeeper as G, settings as S
from agentline_bridge.db import Database
from agentline_bridge.mcp import McpHandler
from agentline_bridge.subscriptions import SubscriptionManager
from agentline_bridge.web import create_app
from tests.helpers import make_config, reset_database
from tests.test_agentline_webhook import SECRET, sign, sms_envelope

OWNER = "+15042501616"
STRANGER = "+15045550101"
PW = "correct horse battery"


class FakeAgentLine:
    def __init__(self):
        self.sent, self.responses = [], []

    def __call__(self, cfg, to, body):
        self.sent.append((to, body))
        if self.responses:
            return self.responses.pop(0)
        return 200, {"id": f"msg_{len(self.sent)}"}, None


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(self.tmp.name, agentline_webhook_secret=SECRET, agentline_webhook_enabled=True,
                               agentline_api_key="al_test", smtp_host="smtp.example.com", smtp_from="gw@example.com",
                               call_email_to="john@example.com", call_routing="email")
        self.db = Database(self.cfg.db_url)
        if self.cfg.database_url:
            reset_database(self.db)
        self.al = FakeAgentLine()
        p = mock.patch.object(G, "post_sms", self.al)
        p.start()
        self.addCleanup(p.stop)
        self.owner = C.create(self.db, {"name": "John", "phones": [OWNER]}, "admin:john")
        C.set_owner(self.db, self.owner["id"], "admin:john")
        self.mcp = McpHandler(self.cfg, self.db, SubscriptionManager(self.cfg, self.db, None))
        self.n = 0

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    # -- helpers --
    def text_in(self, frm, body, eid=None):
        self.n += 1
        eid = eid or f"evt_{self.n}"
        raw = json.dumps(sms_envelope(eid=eid, agent="agt_test", from_number=frm, body=body,
                                      message_id=f"m{self.n}")).encode()
        status, _ = agentline.handle_webhook(self.db, self.cfg, {"X-Webhook-Signature": sign(raw)}, raw, "127.0.0.1")
        self.assertEqual(status, 200)
        r = self.db.one("SELECT outcome FROM webhook_receipts WHERE provider_event_id=? ORDER BY id DESC", (eid,))
        return r["outcome"]

    def call_in(self, frm, etype="call.completed", call_id=None):
        self.n += 1
        env = {"event_type": etype, "event_id": f"evt_c{self.n}", "agent_id": "agt_test",
               "payload": {"call_id": call_id or f"call_test{self.n:04d}", "from_number": frm,
                           "to_number": "+12105550000", "direction": "inbound", "status": "completed",
                           "duration_seconds": 30, "transcript": []}}
        raw = json.dumps(env).encode()
        agentline.handle_webhook(self.db, self.cfg, {"X-Webhook-Signature": sign(raw)}, raw, "127.0.0.1")
        return self.db.one("SELECT outcome FROM webhook_receipts WHERE provider_event_id=?", (env["event_id"],))["outcome"]

    def outbox(self, kind=None):
        sql = "SELECT * FROM sms_outbox" + (" WHERE kind=?" if kind else "") + " ORDER BY id"
        return self.db.query(sql, (kind,) if kind else ())

    def events(self):
        return [json.loads(r["data_json"]) for r in self.db.query("SELECT data_json FROM events ORDER BY received_at")]

    def contact(self, number):
        return G.contact_for_number(self.db, self.cfg, number)

    def send(self):
        G.SmsSender(self.cfg, self.db).run_once()

    def code_for(self, number):
        return G.open_request(self.db, self.contact(number)["id"])["code"]

    def tool(self, _tool, **args):
        return self.mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": _tool, "arguments": args}})["result"]


class Incoming(Base):
    def test_unknown_sender_held_then_approved_by_text(self):
        self.assertEqual(self.text_in(STRANGER, "Hi, is this Dante?"), "held")
        c = self.contact(STRANGER)
        self.assertEqual((c["status"], c["created_by"]), ("pending", "system"))
        self.assertEqual(self.events(), [])  # Dante not told yet
        notice = self.outbox("admin_notice")[0]
        code = self.code_for(STRANGER)
        self.assertEqual(notice["to_number"], OWNER)
        self.assertIn(f"APPROVED {code}", notice["body"])
        self.assertNotIn("is this Dante", notice["body"])  # untrusted text never goes into the notice
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM email_outbox WHERE kind='approval'")["n"], 1)
        # A second text waits too; no second notice.
        self.assertEqual(self.text_in(STRANGER, "hello?"), "held")
        self.assertEqual(len(self.outbox("admin_notice")), 1)
        # John approves from his phone.
        self.assertEqual(self.text_in(OWNER, f"approved {code}"), "admin_command")
        self.assertEqual(self.contact(STRANGER)["status"], "active")
        ev = self.events()
        self.assertEqual(sorted(e["body"] for e in ev), ["Hi, is this Dante?", "hello?"])
        self.assertTrue(all(e["heldForApproval"] and e["senderContact"]["status"] == "active" for e in ev))
        self.assertEqual(self.outbox("approved")[0]["to_number"], STRANGER)
        self.assertIn("is now Active", self.outbox("admin_reply")[0]["body"])
        # From now on texts go straight to Dante.
        self.assertEqual(self.text_in(STRANGER, "thanks"), "accepted")

    def test_text_commands_need_owner_number_and_code(self):
        self.text_in(STRANGER, "hi")
        code = self.code_for(STRANGER)
        self.assertEqual(self.text_in(OWNER, "APPROVED 0000" if code != "0000" else "APPROVED 0001"), "admin_command")
        self.assertIn("No contact is waiting", self.outbox("admin_reply")[0]["body"])
        self.assertEqual(self.contact(STRANGER)["status"], "pending")
        # Someone else (or a spoofer without the code) sending the command gets nothing approved.
        other = "+15045550102"
        self.assertEqual(self.text_in(other, f"APPROVED {code}"), "held")
        self.assertEqual(self.contact(STRANGER)["status"], "pending")
        # With text approvals off, the owner's "APPROVED 1234" is an ordinary message.
        S.put(self.cfg, self.db, "approval_notify", "email", "test")
        self.assertEqual(self.text_in(OWNER, f"APPROVED {code}"), "accepted")

    def test_reject_and_drop_by_text(self):
        a, b = "+15045550111", "+15045550112"
        self.text_in(a, "hi")
        self.text_in(b, "hi")
        self.text_in(OWNER, f"REJECT {self.code_for(a)}")
        self.text_in(OWNER, f"drop {self.code_for(b)}")
        self.assertEqual((self.contact(a)["status"], self.contact(b)["status"]), ("reject", "drop"))
        self.assertEqual(self.outbox("rejected")[0]["to_number"], a)
        self.assertEqual(self.outbox("dropped")[0]["to_number"], b)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM held_messages WHERE discarded_at IS NULL")["n"], 0)
        # Reject: restricted reply, once per cooldown. Drop: logged only.
        self.assertEqual(self.text_in(a, "why?"), "restricted")
        self.assertEqual(self.text_in(a, "hello??"), "restricted")
        self.assertEqual(len(self.outbox("restricted")), 1)
        self.assertIn("restricted from this service", self.outbox("restricted")[0]["body"])
        self.assertEqual(self.text_in(b, "hi again"), "dropped")
        self.assertEqual(len(self.outbox("dropped")), 1)  # the drop notice is one-time
        # JOIN doesn't get a rejected or dropped person back into the queue.
        self.assertEqual(self.text_in(a, "JOIN"), "restricted")
        self.assertEqual(self.text_in(b, "JOIN"), "dropped")
        self.assertIsNone(G.open_request(self.db, self.contact(a)["id"]))

    def test_stop_and_rejoin(self):
        c = C.create(self.db, {"name": "Ann", "phones": ["+15045550120"]}, "admin:john")
        self.assertEqual(self.text_in("+15045550120", "Stop."), "opted_out")
        self.assertEqual(C.get(self.db, c["id"])["status"], "opt_out")
        self.assertIn("unsubscribed", self.outbox("optout_confirm")[0]["body"])
        mail = self.db.query("SELECT subject, body FROM email_outbox WHERE kind='optout'")
        self.assertEqual(len(mail), 1)
        self.assertIn('Ann (+1 504-555-0120) opted out by texting "STOP"', mail[0]["body"])
        self.assertEqual(self.text_in("+15045550120", "stop"), "opted_out")  # again: no second email
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM email_outbox WHERE kind='optout'")["n"], 1)
        self.assertEqual(self.text_in("+15045550120", "but wait"), "ignored_opt_out")
        self.assertEqual(self.events(), [])
        self.assertEqual(self.text_in("+15045550120", "unstop"), "join")
        self.assertEqual(C.get(self.db, c["id"])["status"], "pending")
        self.assertEqual(G.open_request(self.db, c["id"])["reason"], "join")
        # STOP from a number with no contact creates one, opted out.
        self.assertEqual(self.text_in("+15045550121", "UNSUBSCRIBE"), "opted_out")
        self.assertEqual(self.contact("+15045550121")["status"], "opt_out")
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM email_outbox WHERE kind='optout'")["n"], 2)
        S.put(self.cfg, self.db, "optout_notify_email", False, "test")  # the setting turns it off
        self.assertEqual(self.text_in("+15045550122", "STOP"), "opted_out")
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM email_outbox WHERE kind='optout'")["n"], 2)

    def test_keywords_from_active_contacts(self):
        C.create(self.db, {"name": "Ann", "phones": ["+15045550120"]}, "admin:john")
        self.assertEqual(self.text_in("+15045550120", "JOIN"), "accepted")  # just a message for Dante
        self.assertEqual(self.text_in("+15045550120", "please stop by at 5"), "accepted")  # not a bare keyword
        S.put(self.cfg, self.db, "optout_keywords", ["STOP", "HALT"], "test")
        self.assertEqual(self.text_in("+15045550120", "halt"), "opted_out")

    def test_join_from_unknown(self):
        self.assertEqual(self.text_in(STRANGER, "JOIN"), "join")
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM held_messages")["n"], 0)  # the keyword isn't held
        self.text_in(OWNER, f"APPROVED {self.code_for(STRANGER)}")
        self.assertIn("approved", self.outbox("approved")[0]["body"])

    def test_calls(self):
        r = C.create(self.db, {"name": "R", "phones": ["+15045550130"], "status": "reject"}, "admin:john")
        C.create(self.db, {"name": "D", "phones": ["+15045550131"], "status": "drop"}, "admin:john")
        C.create(self.db, {"name": "O", "phones": ["+15045550132"], "status": "opt_out"}, "admin:john")
        self.assertEqual(self.call_in("+15045550130"), "restricted")
        self.assertEqual(self.outbox("restricted")[0]["contact_id"], r["id"])
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM email_outbox WHERE kind LIKE 'call%'")["n"], 0)
        with mock.patch("agentline_bridge.call_policy.hang_up_async") as hang:
            self.assertEqual(self.call_in("+15045550131", "call.received", "call_drop0001"), "call_hangup")
            hang.assert_called_once()
        self.assertEqual(self.call_in("+15045550131"), "dropped")
        self.assertEqual(self.call_in("+15045550132"), "emailed")  # opt-out: calls follow call routing
        self.assertEqual(self.call_in(STRANGER), "emailed")  # unknown callers too

    def test_webhook_retry_runs_rules_once(self):
        self.assertEqual(self.text_in(STRANGER, "hi", eid="evt_same"), "held")
        self.assertEqual(self.text_in(STRANGER, "hi", eid="evt_same"), "duplicate")
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM held_messages")["n"], 1)
        self.assertEqual(len(self.outbox("admin_notice")), 1)

    def test_notify_choices(self):
        S.put(self.cfg, self.db, "approval_notify", "email", "test")
        self.text_in(STRANGER, "hi")
        self.assertEqual(len(self.outbox("admin_notice")), 0)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM email_outbox WHERE kind='approval'")["n"], 1)
        # Text only, but no OWNER contact: falls back to email.
        S.put(self.cfg, self.db, "approval_notify", "text", "test")
        C.set_owner(self.db, None, "admin:john")
        self.text_in("+15045550199", "hi")
        self.assertEqual(len(self.outbox("admin_notice")), 0)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM email_outbox WHERE kind='approval'")["n"], 2)
        body = self.db.one("SELECT body FROM email_outbox WHERE kind='approval' ORDER BY id DESC")["body"]
        self.assertIn("https://dante.jlssrv.com/admin/contacts/ct_", body)

    def test_admin_notice_cap(self):
        S.put(self.cfg, self.db, "admin_notice_texts_per_hour", 2, "test")
        for i in range(4):
            self.text_in(f"+1504555014{i}", "hi")
        self.assertEqual(len(self.outbox("admin_notice")), 2)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM email_outbox WHERE kind='approval'")["n"], 4)


class DanteSends(Base):
    def test_active_contact_sent(self):
        c = C.create(self.db, {"name": "Ann", "phones": ["+15045550120"]}, "admin:john")
        r = self.tool("send_sms", contact_id=c["id"], body="Hello Ann")
        self.assertEqual(r["structuredContent"]["status"], "sent")
        self.assertEqual(self.al.sent, [("+15045550120", "Hello Ann")])

    def test_new_number_held_until_approved_in_panel(self):
        r = self.tool("send_sms", to="504-555-0150", body="Hi, it's Dante", name="Plumber")
        self.assertEqual(r["structuredContent"]["status"], "held")
        c = self.contact("+15045550150")
        self.assertEqual((c["name"], c["status"], c["created_by"]), ("Plumber", "pending", "system"))
        self.assertEqual(self.al.sent, [])
        self.assertIn("wants to text", self.outbox("admin_notice")[0]["body"])
        G.set_status(self.db, self.cfg, c["id"], "active", "admin:john")
        self.send()
        self.assertIn(("+15045550150", "Hi, it's Dante"), self.al.sent)
        self.assertEqual(self.outbox("approved"), [])  # they never messaged in: no "approved" text

    def test_never_sent_twice_when_worker_runs_meanwhile(self):
        # 2026-12-12: the worker picked up the row send_sms was sending, and John got the text twice.
        c = C.create(self.db, {"name": "John2", "phones": ["+15045550190"]}, "admin:john")
        al = self.al

        def slow_agentline(cfg, to, body):
            G.SmsSender(self.cfg, self.db).run_once()  # the worker wakes up while AgentLine is answering
            return al(cfg, to, body)
        with mock.patch.object(G, "post_sms", slow_agentline):
            r = self.tool("send_sms", contact_id=c["id"], body="once")
        self.assertEqual(r["structuredContent"]["status"], "sent")
        self.assertEqual(len(self.al.sent), 1)
        self.send()
        self.assertEqual(len(self.al.sent), 1)

    def test_stuck_sending_row_retried(self):
        c = C.create(self.db, {"name": "Ann", "phones": ["+15045550120"]}, "admin:john")
        with self.db.transaction() as conn:
            G.queue_sms(conn, dedup_key="x", kind="dante", to="+15045550120", body="hi", contact_id=c["id"],
                        status="sending")
        self.send()
        self.assertEqual(self.al.sent, [])  # someone is sending it
        self.db.execute("UPDATE sms_outbox SET next_attempt_at=?", (int(time.time()) - 3600,))
        self.send()
        self.assertEqual(len(self.al.sent), 1)

    def test_plain_punctuation_and_parts(self):
        c = C.create(self.db, {"name": "Ann", "phones": ["+15045550120"]}, "admin:john")
        body = ("Hi John! This is the outbound test from Dante Bridge. If it reached your phone, let me know "
                "here in ChatGPT. Thanks! \u2014 Dante")
        self.assertEqual(G.segments(body), 2)  # the em dash forces 70-character parts
        r = self.tool("send_sms", contact_id=c["id"], body=body)["structuredContent"]
        self.assertEqual(r["parts"], 1)
        self.assertTrue(self.al.sent[0][1].endswith("Thanks! - Dante"))
        self.assertEqual(G.plain_text("\u201cOK\u201d \u2026 it\u2019s"), '"OK" ... it\'s')
        self.assertEqual(G.segments("x" * 160), 1)
        self.assertEqual(G.segments("x" * 161), 2)
        self.assertEqual(G.segments("\U0001F600" + "x" * 60), 1)
        self.assertEqual(G.segments("\U0001F600" + "x" * 69), 2)
        r = self.tool("send_sms", contact_id=c["id"], body="\U0001F600" + "x" * 100)["structuredContent"]
        self.assertEqual(r["parts"], 2)
        self.assertIn("separate texts, in order", r["note"])
        S.put(self.cfg, self.db, "sms_plain_punctuation", False, "test")
        self.tool("send_sms", contact_id=c["id"], body="a \u2014 b")
        self.assertEqual(self.al.sent[-1][1], "a \u2014 b")

    def test_long_text_split_in_order(self):
        S.put(self.cfg, self.db, "sms_part_gap_s", 0, "test")
        c = C.create(self.db, {"name": "Ann", "phones": ["+15045550120"]}, "admin:john")
        body = ("Hi John, this is Dante testing a longer message through the bridge. The first check is that this "
                "arrives only once. The second is that your phone shows the beginning, middle, and end together "
                "in one message. Please let me know what you see and whether the final sentence is visible. "
                "This is the end.")
        r = self.tool("send_sms", contact_id=c["id"], body=body)["structuredContent"]
        self.assertEqual((r["status"], r["parts"]), ("sent", 2))
        texts = [b for _, b in self.al.sent]
        self.assertNotIn("(1/2)", texts[0])  # no part labels by default (John)
        self.assertTrue(texts[1].endswith("This is the end."))
        self.assertTrue(all(G.segments(t) == 1 for t in texts))
        self.assertTrue(texts[0].startswith("Hi John"))
        self.assertEqual(" ".join(texts), body)  # whole words, nothing added or lost
        S.put(self.cfg, self.db, "sms_number_parts", True, "test")
        self.tool("send_sms", contact_id=c["id"], body=body)
        self.assertTrue(self.al.sent[2][1].endswith("(1/2)") and self.al.sent[3][1].endswith("(2/2)"))

    def test_split_unit(self):
        self.assertEqual(G.split_text("short"), ["short"])
        two = "First sentence is right here and is fairly long. " * 2 + "Second part follows, " * 4
        parts = G.split_text(two, numbered=True)
        self.assertEqual(len(parts), 2)
        self.assertRegex(parts[0], r"long\. \(1/2\)$")  # a sentence break when it costs no extra part
        long_words = " ".join(["word"] * 120)  # 599 characters, no sentence breaks
        parts = G.split_text(long_words)
        self.assertTrue(all(G.segments(p) == 1 for p in parts))
        self.assertEqual(" ".join(parts), long_words)
        emoji = G.split_text("\U0001F600 " + "x " * 80)  # the emoji part is limited to 70 characters
        self.assertEqual(len(emoji), 2)
        self.assertTrue(all(G.segments(p) == 1 for p in emoji))
        self.assertEqual(G.split_text("y" * 400, numbered=False), ["y" * 160, "y" * 160, "y" * 80])

    def test_worker_keeps_part_order_and_stops_after_failure(self):
        S.put(self.cfg, self.db, "sms_part_gap_s", 0, "test")
        c = C.create(self.db, {"name": "Ann", "phones": ["+15045550120"]}, "admin:john")
        with self.db.transaction() as conn:
            G.queue_sms(conn, cfg=self.cfg, dedup_key="g1", kind="approved", to="+15045550120",
                        body="Sentence one is here. " * 12, contact_id=c["id"])
        n = len(self.outbox())
        self.assertGreater(n, 1)
        self.al.responses.append((None, None, "TimeoutError"))  # part 1 fails once
        self.send()
        self.assertEqual(self.al.sent and len(self.al.sent), 1)  # part 2 did not jump ahead
        self.db.execute("UPDATE sms_outbox SET next_attempt_at=0 WHERE status='pending'")
        for _ in range(n + 1):
            self.send()
        rows = self.db.query("SELECT body FROM sms_outbox WHERE group_key='g1' ORDER BY part")
        self.assertEqual([b for _, b in self.al.sent[1:]], [r["body"] for r in rows])  # sent in part order
        # A part refused for good stops the rest.
        with self.db.transaction() as conn:
            G.queue_sms(conn, cfg=self.cfg, dedup_key="g2", kind="approved", to="+15045550120",
                        body="Another sentence here. " * 12, contact_id=c["id"])
        self.al.responses.append((403, {}, "HTTP 403"))
        for _ in range(3):
            self.send()
        st = [r["status"] for r in self.db.query("SELECT status FROM sms_outbox WHERE group_key='g2' ORDER BY part")]
        self.assertEqual(set(st), {"failed"})

    def test_cost_recorded(self):
        c = C.create(self.db, {"name": "Ann", "phones": ["+15045550120"]}, "admin:john")
        self.al.responses.append((200, {"id": "msg_x", "segments": 1, "cost": 0.02}, None))
        self.tool("send_sms", contact_id=c["id"], body="hi")
        r = self.outbox("dante")[0]
        self.assertEqual((r["segments"], r["cost"]), (1, "0.02"))

    def test_refusals(self):
        for st, code in (("opt_out", "opted_out"), ("reject", "contact_not_allowed"), ("drop", "contact_not_allowed")):
            c = C.create(self.db, {"name": st, "phones": [f"+1504555016{len(st)}"], "status": st}, "admin:john")
            r = self.tool("send_sms", contact_id=c["id"], body="hi")
            self.assertTrue(r["isError"])
            self.assertEqual(r["structuredContent"]["error"], code)
        c = C.create(self.db, {"name": "NoText", "phones": ["+15045550170"], "may_text": False}, "admin:john")
        self.assertEqual(self.tool("send_sms", contact_id=c["id"], body="hi")["structuredContent"]["error"],
                         "not_permitted")
        self.assertEqual(self.al.sent, [])

    def test_agentline_opt_out_mirrored(self):
        c = C.create(self.db, {"name": "Ann", "phones": ["+15045550120"]}, "admin:john")
        self.al.responses.append((409, {"detail": "opted out"}, "HTTP 409"))
        r = self.tool("send_sms", contact_id=c["id"], body="hi")
        self.assertEqual(r["structuredContent"]["error"], "opted_out")
        self.assertEqual(C.get(self.db, c["id"])["status"], "opt_out")
        self.assertIn("texted STOP", self.outbox("dante")[0]["last_error"])
        self.assertIn("AgentLine refused", self.db.one("SELECT body FROM email_outbox WHERE kind='optout'")["body"])

    def test_network_error_retried_by_worker(self):
        c = C.create(self.db, {"name": "Ann", "phones": ["+15045550120"]}, "admin:john")
        self.al.responses.append((None, None, "TimeoutError"))
        self.assertEqual(self.tool("send_sms", contact_id=c["id"], body="hi")["structuredContent"]["status"], "queued")
        self.db.execute("UPDATE sms_outbox SET next_attempt_at=0")
        self.send()
        self.assertEqual(self.outbox("dante")[0]["status"], "sent")

    def test_rate_limit_and_dante_cannot_set_status(self):
        S.put(self.cfg, self.db, "sms_sends_per_hour", 1, "test")
        c = C.create(self.db, {"name": "Ann", "phones": ["+15045550120"]}, "admin:john")
        self.tool("send_sms", contact_id=c["id"], body="one")
        self.assertEqual(self.tool("send_sms", contact_id=c["id"], body="two")["structuredContent"]["error"],
                         "rate_limited")
        r = self.mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "update_contact", "arguments": {"id": c["id"], "status": "reject"}}})
        self.assertTrue(r["result"]["isError"])
        # Contacts Dante creates start Pending, so they can't be texted until John approves.
        S.put(self.cfg, self.db, "sms_sends_per_hour", 60, "test")
        made = self.tool("create_contact", name="New", phones=["+15045550180"])["structuredContent"]["created"]
        self.assertEqual(made["status"], "pending")
        self.assertEqual(self.tool("send_sms", contact_id=made["id"], body="x")["structuredContent"]["status"], "held")


class SettingsWords(unittest.TestCase):
    def test_words(self):
        s = S.BY_NAME["optout_keywords"]
        self.assertEqual(S.parse(s, "stop, Opt  out,STOP"), ["STOP", "OPT OUT"])
        with self.assertRaises(S.SettingError):
            S.parse(s, "st*p")
        with self.assertRaises(S.SettingError):
            S.parse(S.BY_NAME["msg_restricted"], "x" * 321)


class Panel(Base):
    def setUp(self):
        super().setUp()
        self.app = create_app(self.cfg, db=self.db)
        self.c = self.app.test_client()
        uri = auth.create_user(self.cfg, self.db, "john", PW)
        totp = pyotp.TOTP(re.search(r"secret=([A-Z2-7]+)", uri).group(1))
        self.db.execute("UPDATE admin_users SET totp_last_step=? WHERE username='john'", (int(time.time() // 30) - 2,))
        tok = lambda url: re.search(r'name="csrf_token" value="([^"]+)"', self.c.get(url).get_data(as_text=True)).group(1)
        self.tok = tok
        self.c.post("/admin/login", data={"csrf_token": tok("/admin/login"), "username": "john", "password": PW})
        self.c.post("/admin/totp", data={"csrf_token": tok("/admin/totp"), "code": totp.now()})

    def test_approvals_page_and_buttons(self):
        self.text_in(STRANGER, "<b>hi</b> from outside")
        cid = self.contact(STRANGER)["id"]
        page = self.c.get("/admin/approvals").get_data(as_text=True)
        self.assertIn("texted Dante for the first time", page)
        cpage = self.c.get(f"/admin/contacts/{cid}").get_data(as_text=True)
        self.assertIn("Waiting for your approval", cpage)
        self.assertIn("&lt;b&gt;hi&lt;/b&gt;", cpage)  # held text shown escaped
        self.assertIn("Contacts</a>", cpage)  # the nav still renders
        self.c.post(f"/admin/contacts/{cid}/status", data={"csrf_token": self.tok("/admin/approvals"),
                                                           "status": "active", "back": "/admin/approvals"})
        self.assertEqual(self.contact(STRANGER)["status"], "active")
        self.assertEqual(len(self.events()), 1)
        self.assertIn("Nobody is waiting", self.c.get("/admin/approvals").get_data(as_text=True))
        self.assertIn("approved", self.c.get("/admin/texts").get_data(as_text=True))

    def test_status_change_in_edit_form_resolves(self):
        self.text_in(STRANGER, "hi")
        cid = self.contact(STRANGER)["id"]
        page = self.c.get(f"/admin/contacts/{cid}").get_data(as_text=True)
        form = {"csrf_token": re.search(r'name="csrf_token" value="([^"]+)"', page).group(1), "name": "Stranger",
                "phones": STRANGER, "emails": "", "tags": "", "preferred_channel": "any", "trust_level": "normal",
                "status": "reject", "may_text": "on", "user_notes": "", "agent_notes": "", "instructions": ""}
        self.assertEqual(self.c.post(f"/admin/contacts/{cid}", data=form).status_code, 302)
        self.assertEqual(self.contact(STRANGER)["status"], "reject")
        self.assertEqual(len(self.outbox("rejected")), 1)
        self.assertIn("reject", self.c.get("/admin/contacts?status=reject").get_data(as_text=True).lower())
