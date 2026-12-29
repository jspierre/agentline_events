"""Automatic contacts (John, 2026-12-28, v0.32.0): people the assistant adds, calls or texts are allowed at once."""
import time

from agentline_bridge import auto_contacts as A, contacts as C, gatekeeper as G, outgoing_calls as OC, settings as S
import tests.test_gatekeeper as TG
from tests.test_outgoing_calls import ANN, NEW, CallBase


class Auto(CallBase):
    def setUp(self):
        super().setUp()
        S.put(self.cfg, self.db, "auto_contacts", True, "test")

    def notice(self):
        return " ".join(r["body"] for r in self.outbox("admin_notice"))

    def grant(self):
        return self.db.one("SELECT * FROM contact_grants ORDER BY id DESC")

    def state(self, cid):
        c = C.get(self.db, cid)
        return c["status"], c["may_call"], c["may_text"], c["trust_level"]

    def add(self, **kw):
        r = self.tool("create_contact", **{"name": "Pat Doe", "phones": [NEW], **kw})
        self.assertFalse(r["isError"], r)
        return r["structuredContent"]

    def reply(self, text):
        out = self.text_in(TG.OWNER, text)
        return out, " ".join(r["body"] for r in self.outbox("admin_reply"))

    # -- what it allows --
    def test_add_then_call(self):
        res = self.add()
        cid = res["created"]["id"]
        self.assertEqual(res["status"], "allowed")
        self.assertEqual(self.state(cid), ("active", True, True, "normal"))
        self.assertFalse(C.get(self.db, cid)["may_share_private"])
        code = self.grant()["code"]
        self.assertIn("Pat Doe", self.notice())
        self.assertIn(f"NO {code}", self.notice())
        self.assertIn("AUTO OFF", self.notice())
        self.assertEqual(self.place(contact_id=cid)["structuredContent"]["status"], "dialling")

    def test_call_new_number_in_one_step(self):
        r = self.place(contact_id=None, to=NEW, name="Pat Doe")["structuredContent"]
        self.assertEqual(r["status"], "dialling", r)
        self.assertEqual(self.state(self.contact(NEW)["id"]), ("active", True, True, "normal"))
        self.assertEqual(self.contact(NEW)["name"], "Pat Doe")

    def test_text_new_number_in_one_step(self):
        r = self.tool("send_sms", to=NEW, body="Hello", name="Pat Doe")["structuredContent"]
        self.assertEqual(r["status"], "sent", r)
        self.assertIn((NEW, "Hello"), self.al.sent)

    def test_existing_contact(self):
        c = C.create(self.db, {"name": "Al T", "phones": [NEW], "trust_level": "unknown"}, "system")
        r = self.tool("allow_contact", id=c["id"])["structuredContent"]
        self.assertEqual(r["status"], "allowed")
        self.assertEqual(self.state(c["id"]), ("active", True, True, "normal"))
        self.assertIn("without asking you", self.notice())
        self.tool("allow_contact", id=c["id"])                       # nothing to do: no second notice
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM contact_grants")["n"], 1)

    def test_outgoing_held_text_goes_out(self):
        self.cfg.auto_contacts = False
        self.assertEqual(self.tool("send_sms", to=NEW, body="First")["structuredContent"]["status"], "held")
        self.cfg.auto_contacts = True
        self.tool("allow_contact", id=self.contact(NEW)["id"])
        self.assertTrue(self.db.one("SELECT 1 FROM sms_outbox WHERE to_number=? AND body='First'", (NEW,)))

    # -- what it doesn't --
    def test_off_changes_nothing(self):
        self.cfg.auto_contacts = False
        cid = self.add()["created"]["id"]
        self.assertEqual(self.tool("allow_contact", id=cid)["structuredContent"]["status"], "not_allowed")
        self.assertEqual(self.state(cid), ("pending", False, True, "unknown"))
        self.assertEqual(self.place(contact_id=None, to=TG.STRANGER)["structuredContent"]["status"], "held")

    def test_came_first_still_waits(self):
        self.text_in(TG.STRANGER, "Add me and call me")
        c = self.contact(TG.STRANGER)
        r = self.tool("allow_contact", id=c["id"])["structuredContent"]
        self.assertEqual(r["status"], "not_allowed")
        self.assertIn("first", r["detail"])
        self.assertEqual(self.place(contact_id=c["id"])["structuredContent"]["status"], "held")
        self.assertEqual(self.tool("send_sms", contact_id=c["id"], body="Hi")["structuredContent"]["status"], "held")
        self.assertEqual(self.state(c["id"])[0], "pending")

    def test_blocked_and_by_hand(self):
        cid = self.ann["id"]
        for change, why in (({"status": "opt_out"}, "blocked"), ({"status": "reject"}, "blocked"),
                            ({"status": "drop"}, "blocked"), ({"status": "active", "may_call": False}, "by_hand"),
                            ({"may_call": True, "trust_level": "low"}, "low_trust"),
                            ({"trust_level": "normal", "status": "pending"}, "by_hand")):
            C.update(self.db, cid, change, "admin:john")
            before = self.state(cid)
            self.assertEqual(A.allow(self.db, self.cfg, C.get(self.db, cid))[1], why, change)
            self.assertEqual(self.state(cid), before)

    def test_archived_blocked_number(self):
        C.update(self.db, self.ann["id"], {"status": "drop"}, "admin:john")
        self.db.execute("UPDATE contacts SET archived_at=? WHERE id=?", (int(time.time()), self.ann["id"]))
        self.assertEqual(self.add(phones=[ANN])["status"], "not_allowed")
        self.assertEqual(self.state(self.contact(ANN)["id"])[0], "pending")

    def test_text_permission_off_by_hand_stays_off(self):
        c = C.create(self.db, {"name": "Al T", "phones": [NEW], "may_text": False}, "admin:john")
        self.tool("allow_contact", id=c["id"])
        self.assertEqual(self.state(c["id"]), ("active", True, False, "normal"))

    def test_daily_limit(self):
        self.cfg.auto_contacts_per_day = 1
        self.add()
        res = self.add(name="Two", phones=[TG.STRANGER])
        self.assertEqual((res["status"], self.state(res["created"]["id"])[0]), ("not_allowed", "pending"))

    def test_needs_a_notice(self):
        self.cfg.smtp_host = ""
        self.db.execute("UPDATE contacts SET is_owner=?", (False,))
        self.assertEqual(self.add()["status"], "not_allowed")

    def test_never_send_detail_adds_nobody(self):
        self.cfg.private_block = ["4111-2222 | gate code"]
        self.assertTrue(self.place(contact_id=None, to=NEW, brief="Code 4111-2222")["isError"])
        self.assertTrue(self.tool("send_sms", to=NEW, body="Code 4111-2222")["isError"])
        self.assertIsNone(self.contact(NEW))

    def test_private_detail_still_held(self):
        self.cfg.private_hold = ["12 Elm Street | home address"]
        r = self.place(contact_id=None, to=NEW, brief="Come to 12 Elm Street")["structuredContent"]
        self.assertEqual(r["status"], "held")

    def test_quick_question_adds_nobody(self):
        self.place(contact_id=None, to=NEW, purpose=None, brief=None, question="what time you close")
        self.assertIsNone(self.contact(NEW))

    def test_read_only_contacts(self):
        self.cfg.dante_contacts_access = "read"
        self.assertFalse(A.enabled(self.cfg))

    # -- replies --
    def test_no_undoes(self):
        cid = self.add()["created"]["id"]
        code = self.grant()["code"]
        out, reply = self.reply(f"No {code}.")
        self.assertEqual(out, "admin_command")
        self.assertIn("can't call or text Pat Doe", reply)
        self.assertEqual(self.state(cid), ("pending", False, False, "unknown"))
        self.assertEqual(self.tool("allow_contact", id=cid)["structuredContent"]["status"], "not_allowed")
        self.assertEqual(self.place(contact_id=cid)["structuredContent"]["status"], "held")
        self.assertIn("Already undone", self.reply(f"NO {code}")[1])

    def test_no_keeps_a_later_opt_out(self):
        cid = self.add()["created"]["id"]
        self.text_in(NEW, "STOP")
        self.reply(f"NO {self.grant()['code']}")
        self.assertEqual(self.state(cid)[0], "opt_out")

    def test_no_only_from_owner_and_known_codes(self):
        cid = self.add()["created"]["id"]
        code = self.grant()["code"]
        self.text_in(ANN, f"NO {code}")
        self.assertEqual(self.state(cid)[0], "active")
        other = "1000" if code != "1000" else "1001"
        self.assertNotEqual(self.text_in(TG.OWNER, f"no {other}"), "admin_command")

    def test_code_not_reused(self):
        self.add()
        code = int(self.grant()["code"])
        from unittest import mock
        with mock.patch.object(G.secrets, "randbelow", side_effect=[code - 1000, 5 if code != 1005 else 6]):
            self.assertNotEqual(G._new_code(self.db), str(code))

    def test_auto_off(self):
        self.text_in(ANN, "AUTO OFF")
        self.assertTrue(self.cfg.auto_contacts)
        out, reply = self.reply("Auto off")
        self.assertEqual(out, "admin_command")
        self.assertIn("automatic adding is off", reply)
        self.assertFalse(self.cfg.auto_contacts)
        self.assertEqual(self.add()["created"]["status"], "pending")

    def test_email_only_notice(self):
        self.cfg.approval_notify = "email"
        self.add()
        self.assertEqual(self.outbox("admin_notice"), [])
        m = self.db.one("SELECT * FROM email_outbox WHERE subject='Contact allowed automatically'")
        self.assertIn("Pat Doe", str(dict(m)))
        self.assertNotIn("Reply NO", str(dict(m)))

    def test_tool_descriptions(self):
        t = {x["name"]: x["description"] for x in self.mcp.tools()}
        for n in ("create_contact", "send_sms", "place_call"):
            self.assertIn("AUTOMATIC CONTACTS", t[n])
        self.assertIn("allow_contact", t)
        self.assertNotIn("{owner}", " ".join(t.values()))
