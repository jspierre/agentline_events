"""v0.16.0: introduction_needed on contacts (John, 2026-12-13).

Any text either way, or a call from the person, sets it to "none" before Dante sees the event; it becomes
"short" and then "full" as days pass with no conversation. "never" is left alone, a level John sets by hand
holds until the next conversation, and a new contact keeps the panel's default until its first conversation.
"""

import json
import re
import time

from agentline_bridge import contacts as C, gatekeeper as G
from tests import test_contacts
from tests.test_contacts import csrf
from tests.test_gatekeeper import Base

ANN = "+15045550123"
DAY = 86400


class Introductions(Base):
    def setUp(self):
        super().setUp()
        self.ann = C.create(self.db, {"name": "Ann", "phones": [ANN]}, "admin:john")

    def age(self, contact_id, days):
        """Pretend the last conversation was `days` ago."""
        self.db.execute("UPDATE contacts SET last_conversation_at=? WHERE id=?",
                        (int(time.time()) - int(days * DAY), contact_id))

    def refresh(self):
        return C.refresh_introductions(self.db, self.cfg.introduction_full_days, self.cfg.introduction_short_days)

    def level(self, contact_id):
        return C.get(self.db, contact_id)["introduction_needed"]

    def test_new_contacts_take_the_default(self):
        self.assertEqual(self.level(self.ann["id"]), "full")
        self.cfg.introduction_default = "short"
        r = self.tool("create_contact", name="Bob", phones=["504-555-0177"])
        self.assertEqual(r["structuredContent"]["created"]["introduction_needed"], "short")
        self.assertEqual(G.ensure_contact(self.db, self.cfg, "+15045550188", "pending")["introduction_needed"],
                         "short")
        # No conversation yet: the calculation leaves the default alone.
        self.refresh()
        self.assertEqual(self.level(self.ann["id"]), "full")

    def test_incoming_text_resets_before_dante_sees_it(self):
        self.age(self.ann["id"], 200)
        self.refresh()
        self.assertEqual(self.level(self.ann["id"]), "full")
        self.assertEqual(self.text_in(ANN, "hi, it's Ann"), "accepted")
        self.assertEqual(self.events()[-1]["senderContact"]["introductionNeeded"], "none")
        c = C.get(self.db, self.ann["id"])
        self.assertEqual(c["introduction_needed"], "none")
        self.assertAlmostEqual(c["last_conversation_at"], time.time(), delta=5)

    def test_unknown_sender_gets_the_default(self):
        # John, 2026-12-13: a contact created by its own first text is new, like a new outgoing number.
        self.cfg.introduction_default = "short"
        self.text_in("+15045550199", "hello?")
        c = self.contact("+15045550199")
        self.assertEqual((c["introduction_needed"], c["last_conversation_at"]), ("short", None))
        self.refresh()
        self.assertEqual(self.contact("+15045550199")["introduction_needed"], "short")
        # Its next text counts like anyone else's.
        self.text_in("+15045550199", "anyone there?")
        self.assertEqual(self.contact("+15045550199")["introduction_needed"], "none")

    def test_dantes_text_resets_once_sent(self):
        self.age(self.ann["id"], 10)
        self.refresh()
        self.assertEqual(self.level(self.ann["id"]), "short")
        r = self.tool("send_sms", contact_id=self.ann["id"], body="Hey Ann, Dante here")
        self.assertEqual(r["structuredContent"]["status"], "sent")
        self.assertEqual(self.level(self.ann["id"]), "none")

    def test_system_texts_do_not_count(self):
        self.age(self.ann["id"], 40)
        self.refresh()
        with self.db.transaction() as c:
            G.queue_sms(c, cfg=self.cfg, dedup_key="notice:1", kind="restricted", to=ANN, body="restricted",
                        contact_id=self.ann["id"])
        self.send()
        self.assertEqual(self.level(self.ann["id"]), "full")

    def test_call_resets(self):
        self.age(self.ann["id"], 40)
        self.refresh()
        self.call_in(ANN, etype="call.received")
        self.assertEqual(self.level(self.ann["id"]), "none")

    def test_levels_follow_the_days(self):
        cid = self.ann["id"]
        for days, want in ((0, "none"), (6.9, "none"), (7, "short"), (29.9, "short"), (30, "full"), (400, "full")):
            self.age(cid, days)
            self.refresh()
            self.assertEqual(self.level(cid), want, days)
        # The settings change the thresholds.
        self.cfg.introduction_full_days, self.cfg.introduction_short_days = 60, 2
        self.age(cid, 40)
        self.refresh()
        self.assertEqual(self.level(cid), "short")
        self.assertEqual(self.refresh(), 0)  # nothing to do the second time

    def test_never_is_left_alone(self):
        C.update(self.db, self.ann["id"], {"introduction_needed": "never"}, "admin:john")
        self.age(self.ann["id"], 400)
        self.refresh()
        self.assertEqual(self.level(self.ann["id"]), "never")
        self.text_in(ANN, "hi")
        self.assertEqual(self.level(self.ann["id"]), "never")
        self.assertEqual(self.events()[-1]["senderContact"]["introductionNeeded"], "never")

    def test_manual_level_holds_until_next_conversation(self):
        cid = self.ann["id"]
        self.age(cid, 3)
        self.refresh()
        C.update(self.db, cid, {"introduction_needed": "full"}, "admin:john")
        self.assertTrue(C.get(self.db, cid)["introduction_manual"])
        self.refresh()
        self.assertEqual(self.level(cid), "full")
        self.text_in(ANN, "hi again")
        c = C.get(self.db, cid)
        self.assertEqual((c["introduction_needed"], c["introduction_manual"]), ("none", False))
        self.age(cid, 8)
        self.refresh()
        self.assertEqual(self.level(cid), "short")

    def test_dante_reads_but_cannot_change_it(self):
        r = self.tool("get_contact", id=self.ann["id"])["structuredContent"]["contact"]
        self.assertEqual(r["introduction_needed"], "full")
        self.assertIsNone(r["last_conversation_at"])
        self.assertNotIn("introduction_manual", r)
        self.assertNotIn("introduction_needed", r["editable_by_you"])
        s = self.tool("search_contacts", query="Ann")["structuredContent"]["contacts"][0]
        self.assertEqual(s["introductionNeeded"], "full")
        r = self.tool("update_contact", id=self.ann["id"], introduction_needed="none")
        self.assertTrue(r.get("isError"))
        with self.assertRaises(C.ContactError):
            C.clean_fields({"introduction_needed": "sometimes"})


class Panel(test_contacts.Panel):
    # Its login and form only: don't run its tests again here.
    locals().update({n: None for n in dir(test_contacts.Panel) if n.startswith("test_")})

    def test_contact_form(self):
        self.cfg.introduction_default = "short"
        page = self.c.get("/admin/contacts/new").get_data(as_text=True)
        self.assertIn('<option value="short" selected>', page)
        r = self.c.post("/admin/contacts/new", data=self.form(introduction_needed="short", introduction_was="short"))
        cid = r.headers["Location"].rsplit("/", 1)[1]
        c = C.get(self.db, cid)
        self.assertEqual((c["introduction_needed"], c["introduction_manual"]), ("short", False))
        # The gateway moved the level while the page was open: saving other fields doesn't pin the old one.
        self.db.execute("UPDATE contacts SET introduction_needed='full' WHERE id=?", (cid,))
        self.c.post(f"/admin/contacts/{cid}", data=self.form(introduction_needed="short", introduction_was="short",
                                                             agent_notes="x"))
        c = C.get(self.db, cid)
        self.assertEqual((c["introduction_needed"], c["introduction_manual"]), ("full", False))
        # John changes it: set by hand.
        self.c.post(f"/admin/contacts/{cid}", data=self.form(introduction_needed="never", introduction_was="full"))
        c = C.get(self.db, cid)
        self.assertEqual((c["introduction_needed"], c["introduction_manual"]), ("never", True))
        self.assertIn("Last conversation: none yet", self.c.get(f"/admin/contacts/{cid}").get_data(as_text=True))

    def test_short_days_must_be_fewer_than_full(self):
        page = self.c.get("/admin/settings").get_data(as_text=True)
        self.assertIn("Days between full introductions", page)
        r = self.c.post("/admin/settings", data={"csrf_token": csrf(page), "introduction_short_days": "30",
                                                 "introduction_full_days": "30"})
        self.assertIn("must be fewer days than full introductions", r.get_data(as_text=True))
        self.assertEqual(self.cfg.introduction_short_days, 7)
        self.c.post("/admin/settings", data={"csrf_token": csrf(page), "introduction_short_days": "3",
                                             "introduction_full_days": "45"})
        self.assertEqual((self.cfg.introduction_short_days, self.cfg.introduction_full_days), (3, 45))
