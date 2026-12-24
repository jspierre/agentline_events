"""Open booking (John, 2026-12-24): with "Anyone can make an appointment with me" on, anyone may book by
text or call whatever their status or whether they are in the contacts; only Drop (blocked) contacts can't."""
import json

from agentline_bridge import contacts as C, settings as S
import tests.test_call_questions as TQ
import tests.test_gatekeeper as TG
from tests.test_scheduling import future

STRANGER, PAM, ROB, DAN, OPT = "+15045550170", "+15045550171", "+15045550172", "+15045550173", "+15045550174"


class OpenBooking(TG.Base):
    def setUp(self):
        super().setUp()
        self.cfg.scheduling_open = True
        self.cfg.approval_notify = "both"
        self.pam = C.create(self.db, {"name": "Pam Pending", "phones": [PAM], "status": "pending"}, "admin:john")
        self.rob = C.create(self.db, {"name": "Rob Reject", "phones": [ROB], "status": "reject"}, "admin:john")
        self.dan = C.create(self.db, {"name": "Dan Drop", "phones": [DAN], "status": "drop"}, "admin:john")
        self.opt = C.create(self.db, {"name": "Ola Optout", "phones": [OPT], "status": "opt_out"}, "admin:john")

    def last_event(self):
        evs = self.events()
        return evs[-1] if evs else None

    def test_tools_shown_with_open_booking_alone(self):
        self.cfg.scheduling_enabled = False
        names = {t["name"] for t in self.mcp.tools()}
        self.assertTrue({"get_scheduling_rules", "appointment_booked"} <= names)
        self.cfg.scheduling_open = False
        names = {t["name"] for t in self.mcp.tools()}
        self.assertFalse({"get_scheduling_rules", "appointment_booked"} & names)

    def test_stranger_text_reaches_the_assistant_marked_booking_only(self):
        self.assertEqual(self.text_in(STRANGER, "Hi, can I book a haircut Friday?"), "accepted")
        ev = self.last_event()
        self.assertTrue(ev["booking"]["bookingOnly"])
        self.assertIn("only to book", ev["booking"]["note"])
        self.assertIn("John", ev["booking"]["note"])
        c = G_contact(self.db, self.cfg, STRANGER)
        self.assertEqual(c["status"], "pending")
        self.assertEqual(ev["booking"]["contactId"], c["id"])
        self.assertIn("contact_id " + c["id"], ev["booking"]["note"])
        # John is still asked who they are; nothing is held
        self.assertTrue(self.db.one("SELECT 1 FROM approval_requests WHERE contact_id=? AND resolved_at IS NULL",
                                    (c["id"],)))
        self.assertIsNone(self.db.one("SELECT 1 FROM held_messages WHERE contact_id=?", (c["id"],)))

    def test_without_open_booking_the_stranger_is_held(self):
        self.cfg.scheduling_open = False
        self.assertEqual(self.text_in(STRANGER, "Hi, can I book?"), "held")
        self.assertIsNone(self.last_event())

    def test_reject_texts_through_drop_and_opt_out_do_not(self):
        self.assertEqual(self.text_in(ROB, "Can I book an appointment?"), "accepted")
        self.assertIsNone(self.db.one("SELECT 1 FROM sms_outbox WHERE kind='restricted'"))
        self.assertTrue(self.last_event()["booking"]["bookingOnly"])
        self.assertEqual(self.text_in(DAN, "Can I book?"), "dropped")
        self.assertEqual(self.text_in(OPT, "Can I book?"), "ignored_opt_out")
        self.assertEqual(len(self.events()), 1)

    def test_active_contacts_are_not_marked(self):
        C.create(self.db, {"name": "Ann", "phones": ["+15045550175"]}, "admin:john")
        self.assertEqual(self.text_in("+15045550175", "hi"), "accepted")
        self.assertNotIn("booking", self.last_event())

    def test_reply_after_they_texted_goes_out_without_approval(self):
        self.assertTrue(self.cfg.trust_hold_outgoing)  # would hold texts to unknown-trust contacts
        self.text_in(PAM, "Do you have anything Tuesday?")
        r = self.tool("send_sms", contact_id=self.pam["id"], body="Yes: Tuesday at 3 or 4 PM. Which works?")
        self.assertFalse(r["isError"], r)
        self.assertEqual(r["structuredContent"]["status"], "sent")
        self.text_in(ROB, "Book me in please")
        r = self.tool("send_sms", contact_id=self.rob["id"], body="Thursday at 10 is open.")
        self.assertEqual(r["structuredContent"]["status"], "sent")

    def test_no_reply_without_recent_contact_and_never_to_drop_or_opt_out(self):
        r = self.tool("send_sms", contact_id=self.pam["id"], body="Want an appointment?")
        self.assertEqual(r["structuredContent"]["status"], "held")  # Dante didn't hear from her: approval as before
        self.assertTrue(self.tool("send_sms", contact_id=self.rob["id"], body="hi")["isError"])
        self.text_in(DAN, "book me")
        self.assertTrue(self.tool("send_sms", contact_id=self.dan["id"], body="hi")["isError"])
        self.text_in(OPT, "book me")
        self.assertTrue(self.tool("send_sms", contact_id=self.opt["id"], body="hi")["isError"])

    def test_reply_window_closes(self):
        self.text_in(PAM, "Anything Tuesday?")
        self.db.execute("UPDATE webhook_receipts SET received_at=received_at-?", (25 * 3600,))
        r = self.tool("send_sms", contact_id=self.pam["id"], body="Tuesday at 3?")
        self.assertEqual(r["structuredContent"]["status"], "held")

    def test_private_details_still_held(self):
        self.cfg.private_hold = ["123 Main St | home address"]
        self.text_in(PAM, "Where do we meet?")
        r = self.tool("send_sms", contact_id=self.pam["id"], body="At 123 Main St.")
        self.assertEqual(r["structuredContent"]["status"], "held")

    def test_rules_and_booking_for_any_status_but_drop(self):
        for c in (self.pam, self.rob, self.opt):
            r = self.tool("get_scheduling_rules", contact_id=c["id"])
            self.assertFalse(r["isError"], (c["name"], r))
            self.assertTrue(r["structuredContent"]["bookingOnly"])
        r = self.tool("get_scheduling_rules", contact_id=self.dan["id"])
        self.assertTrue(r["isError"])
        self.assertIn("blocked", r["content"][0]["text"])
        r = self.tool("appointment_booked", contact_id=self.rob["id"], start=future(), title="Haircut")
        self.assertFalse(r["isError"], r)
        mail = self.db.one("SELECT body FROM email_outbox WHERE kind='appointment'")["body"]
        self.assertIn("Rob Reject", mail)
        self.assertIn("Reject", mail)
        self.assertIn("/admin/contacts/" + self.rob["id"], mail)
        self.assertTrue(self.tool("appointment_booked", contact_id=self.dan["id"], start=future(),
                                  title="x")["isError"])

    def test_approved_contacts_only_when_open_booking_is_off(self):
        self.cfg.scheduling_open = False
        self.cfg.scheduling_enabled = True
        self.assertTrue(self.tool("get_scheduling_rules", contact_id=self.pam["id"])["isError"])
        self.assertTrue(self.tool("get_scheduling_rules", phone=STRANGER)["isError"])

    def test_someone_not_in_the_contacts_books_by_phone(self):
        r = self.tool("get_scheduling_rules", phone="504-555-0170")
        self.assertFalse(r["isError"], r)
        res = r["structuredContent"]
        self.assertEqual(res["for"], {"contactId": None, "phone": STRANGER})
        self.assertIn("ask their name", res["note"])
        self.assertIsNone(G_contact(self.db, self.cfg, STRANGER))
        r = self.tool("appointment_booked", phone=STRANGER, name="Sam Walker", start=future(), title="Consultation")
        self.assertFalse(r["isError"], r)
        self.assertTrue(r["structuredContent"]["newContact"])
        c = G_contact(self.db, self.cfg, STRANGER)
        self.assertEqual((c["name"], c["status"]), ("Sam Walker", "pending"))
        req = self.db.one("SELECT * FROM approval_requests WHERE contact_id=?", (c["id"],))
        self.assertEqual(req["reason"], "booking")
        # one notice (the booking), not an extra approval text
        texts = [r["body"] for r in self.db.query("SELECT body FROM sms_outbox WHERE kind='admin_notice'")]
        self.assertEqual(len(texts), 1, texts)
        self.assertIn("Sam Walker", texts[0])
        self.assertIn("new contact", texts[0])
        # a second booking by the same number uses that contact
        r = self.tool("appointment_booked", phone=STRANGER, start=future(days=4), title="Follow-up")
        self.assertFalse(r["structuredContent"]["newContact"])
        self.assertTrue(self.tool("get_scheduling_rules")["isError"])

    def test_drop_is_labelled_as_the_block(self):
        self.assertEqual(C.STATUS_LABELS["drop"], "Drop (blocked)")

    def test_setting_in_its_own_section_and_not_copied(self):
        from agentline_bridge.setup_wizard import copyable
        self.assertEqual(S.BY_NAME["scheduling_open"].section, S.BY_NAME["scheduling_enabled"].section)
        self.assertNotEqual(S.BY_NAME["scheduling_open"].section, S.BY_NAME["private_hold"].section)
        self.assertFalse(copyable("scheduling_open"))


def G_contact(db, cfg, number):
    from agentline_bridge import gatekeeper
    return gatekeeper.contact_for_number(db, cfg, number)


class OpenBookingCalls(TQ.Base):
    mode = "assistant"
    deliver = TQ.Assistant.deliver

    def setUp(self):
        super().setUp()
        self.rx = TQ.FakeChatGPTReceiver(TQ.new_secret())
        self.bridge.rpc("events/subscribe", {"name": "call.question", "arguments": {},
                                             "delivery": {"mode": "webhook", "url": self.rx.url,
                                                          "secret": self.rx.secret}})
        S.put(self.cfg, self.db, "scheduling_open", True, "test")

    def tearDown(self):
        self.rx.close()
        super().tearDown()

    def test_unknown_caller_reaches_the_assistant_marked_booking_only(self):
        row = self.ask(frm=TQ.STRANGER, ask="Can I book a consultation Friday?")
        self.assertEqual((row["mode"], row["route_reason"]), ("assistant", "assistant"))
        evs = self.deliver()
        d = evs[0]["data"]
        self.assertTrue(d["booking"]["bookingOnly"])
        self.assertIsNone(d["senderContact"])
        self.assertEqual(d["booking"]["phone"], TQ.STRANGER)
        self.assertIn("call get_scheduling_rules with phone " + TQ.STRANGER, d["booking"]["note"])
        # the answer isn't refused for the caller being unknown
        err, res = self.tool(callId="call_abc12345", turnId="turn_q1xxxxxx",
                             answer="John is free Friday at 10 or 2.")
        self.assertFalse(err, res)
        self.assertEqual(self.row()["outcome"], "answer")
        self.assertEqual(self.al.done()[0][3], "John is free Friday at 10 or 2.")

    def test_late_answer_is_kept(self):
        self.ask(frm=TQ.STRANGER)
        self.db.execute("UPDATE call_questions SET status='done', outcome='call_ended'")
        err, res = self.tool(callId="call_abc12345", turnId="turn_q1xxxxxx", answer="Friday at 10 works.")
        self.assertTrue(err)
        self.assertEqual(self.row()["answer"], "[too late] Friday at 10 works.")

    def test_active_caller_not_marked(self):
        self.ask()
        self.assertNotIn("booking", self.deliver()[0]["data"])

    def test_drop_caller_gets_the_standard_reply(self):
        C.create(self.db, {"name": "Dan", "phones": [TQ.STRANGER], "status": "drop"}, "admin:test")
        row = self.ask(frm=TQ.STRANGER)
        self.assertEqual((row["mode"], row["route_reason"]), ("reply", "not_allowed"))

    def test_without_open_booking_unknown_callers_get_the_standard_reply(self):
        S.put(self.cfg, self.db, "scheduling_open", False, "test")
        row = self.ask(frm=TQ.STRANGER)
        self.assertEqual((row["mode"], row["route_reason"]), ("reply", "not_allowed"))

