"""Outgoing calls, phase C1: settings, the instructions template with versions, new contacts' may_call."""
import time

from agentline_bridge import contacts as C, outgoing_scripts as OS, settings as S
from agentline_bridge.delivery import DeliveryWorker
import tests.test_gatekeeper as TG

STRANGER = "+15045550177"


class Settings(TG.Base):
    def test_defaults_are_johns(self):
        cfg = self.cfg
        self.assertFalse(cfg.outgoing_calls_enabled)  # nothing is dialled until John turns it on
        self.assertEqual((cfg.call_out_per_day, cfg.call_out_daily_cap), (10, 5.0))
        self.assertEqual((cfg.call_out_tries, cfg.call_out_retry_gap_min), (3, 30))
        self.assertFalse(cfg.call_out_retry_after_voicemail)
        self.assertTrue(cfg.call_out_follow_quiet_hours)
        self.assertEqual(cfg.call_out_routing, "same")
        self.assertFalse(cfg.new_contact_may_call)

    def test_greeting_kind(self):
        s = S.BY_NAME["call_intro_none"]
        self.assertEqual(S.parse(s, "  Hey {first_name},\n it's {voice}. "), "Hey {first_name}, it's {voice}.")
        for bad in ("", "Hi {phone}", "Hi {first_name", "x" * 301, "Hi\x07"):
            with self.assertRaises(S.SettingError):
                S.parse(s, bad)

    def test_saved_and_in_layout(self):
        S.put(self.cfg, self.db, "call_out_daily_cap", S.parse(S.BY_NAME["call_out_daily_cap"], "7.5"), "admin:john")
        self.assertEqual(self.cfg.call_out_daily_cap, 7.5)
        with self.assertRaises(S.SettingError):
            S.parse(S.BY_NAME["call_out_tries"], "0")
        for name in ("outgoing_calls_enabled", "call_intro_never", "call_out_start", "new_contact_may_call"):
            self.assertTrue(S.BY_NAME[name].section)


class NewContacts(TG.Base):
    def test_existing_kept_new_off(self):
        self.assertFalse(C.get(self.db, self.owner["id"])["may_call"])  # a new contact (the column's default too)
        new = C.create(self.db, {"name": "Pat", "phones": ["+15045550101"]}, "admin:john",
                       may_call_default=self.cfg.new_contact_may_call)
        self.assertFalse(new["may_call"])
        on = C.create(self.db, {"name": "Sam", "phones": ["+15045550102"]}, "admin:john", may_call_default=True)
        self.assertTrue(on["may_call"])
        explicit = C.create(self.db, {"name": "Lee", "phones": ["+15045550103"], "may_call": True}, "admin:john")
        self.assertTrue(explicit["may_call"])

    def test_unknown_texter_and_dante_contacts_start_off(self):
        self.text_in(STRANGER, "hello")
        self.assertFalse(self.contact(STRANGER)["may_call"])
        r = self.mcp.contact_tool("create_contact", {"name": "Dana", "phones": ["+15045550104"]})
        self.assertFalse(r.get("isError"), r)
        self.assertFalse(C.find_by_phone(self.db, "+15045550104")[0]["may_call"])


class Template(TG.Base):
    def test_default_version_and_render(self):
        cur = OS.current(self.db)
        self.assertEqual((cur["version"], cur["source"]), (1, "default"))
        self.assertEqual(OS.current(self.db)["id"], cur["id"])  # not written twice
        ann = C.create(self.db, {"name": "Ann Lee", "phones": ["+15045550105"]}, "admin:john")
        text = OS.render(self.cfg, self.db, cur, ann, "Confirm Friday dinner.", "Tacos at 7. Ask {about} parking.",
                         voice_notes="She prefers Annie.")
        self.assertIn("You are Damon, John's AI phone assistant. Dante, John's main assistant, asked you", text)
        self.assertIn("call to Ann Lee for John", text)
        self.assertIn("Why you are calling: Confirm Friday dinner.", text)
        self.assertIn("Ask {about} parking.", text)  # Dante's braces are left alone
        self.assertIn("She prefers Annie.", text)
        self.assertIn("within 10 minutes", text)
        self.assertNotIn("\n\n\n", OS.render(self.cfg, self.db, cur, ann, "p", "b"))  # empty voice notes

    def test_opening_words_follow_introduction_level(self):
        ann = C.create(self.db, {"name": "Ann Lee", "phones": ["+15045550105"]}, "admin:john")
        expect = {"full": "Hi Ann, this is Damon, John's AI assistant. I'm calling for John, and this call is transcribed.",
                  "short": "Hi Ann, it's Damon, John's AI assistant.", "none": "Hey Ann, it's Damon.",
                  "never": "Hey Ann, it's Damon."}
        for level, words in expect.items():
            self.assertEqual(OS.opening_words(self.cfg, self.db, {**ann, "introduction_needed": level}), words)
        self.cfg.voice_name, self.cfg.assistant_name = "Max", "Dot"
        self.cfg.call_intro_never = "Hello {name}, {voice} here for {assistant}."
        self.assertEqual(OS.opening_words(self.cfg, self.db, {**ann, "introduction_needed": "never"}),
                         "Hello Ann Lee, Max here for Dot.")
        # A bare number: full introduction, no name
        self.assertEqual(OS.opening_words(self.cfg, self.db, None),
                         "Hi, this is Max, John's AI assistant. I'm calling for John, and this call is transcribed.")

    def test_check(self):
        for bad, msg in (("", "empty"), ("Call about {purpose}", "{brief}"), ("{purpose} {brief} {secret}", "{secret}"),
                         ("{purpose} {brief} {oops", "brace")):
            with self.assertRaisesRegex(OS.ScriptError, msg.replace("{", r"\{").replace("}", r"\}")):
                OS.check(bad)
        self.assertEqual(OS.check(" {purpose}\r\n{brief} "), "{purpose}\n{brief}")


class Retention(TG.Base):
    def test_finished_outgoing_calls_pruned(self):
        old = int(time.time()) - 40 * 86400
        for status in ("done", "held"):
            self.db.execute("INSERT INTO outgoing_calls(to_number, purpose, brief, status, created_at, updated_at) "
                            "VALUES (?,?,?,?,?,?)", ("+15045550105", "p", "b", status, old, old))
        oid = self.db.one("SELECT id FROM outgoing_calls WHERE status='done'")["id"]
        self.db.execute("INSERT INTO outgoing_call_tries(outgoing_call_id, try_no, started_at, status) VALUES (?,?,?,?)",
                        (oid, 1, old, "answered"))
        DeliveryWorker(self.cfg, self.db, None).cleanup()
        self.assertEqual([r["status"] for r in self.db.query("SELECT status FROM outgoing_calls")], ["held"])
        self.assertIsNone(self.db.one("SELECT id FROM outgoing_call_tries"))


class Panel(TG.Panel):
    test_approvals_page_and_buttons = test_status_change_in_edit_form_resolves = None

    def test_page_publish_diff_restore(self):
        page = self.c.get("/admin/calls/outgoing-script").get_data(as_text=True)
        self.assertIn("Outgoing calls are off", page)
        self.assertIn("Hi Alex, it&#39;s Damon, John&#39;s AI assistant.", page)  # example opening words
        self.assertIn("Why you are calling: Ask whether Saturday", page)
        tok = self.tok("/admin/calls/outgoing-script")
        r = self.c.post("/admin/calls/outgoing-script", data={"csrf_token": tok, "system_prompt": "Only {purpose}",
                                                               "note": ""})
        self.assertEqual(r.status_code, 400)
        self.assertIn("must include {brief}", r.get_data(as_text=True))
        r = self.c.post("/admin/calls/outgoing-script", data={"csrf_token": tok, "note": "shorter",
                                                               "system_prompt": "Call for {owner}: {purpose}\n{brief}"})
        self.assertEqual(r.status_code, 302)
        cur = OS.current(self.db)
        self.assertEqual((cur["version"], cur["note"]), (2, "shorter"))
        diff = self.c.get(f"/admin/calls/outgoing-script/{cur['id']}").get_data(as_text=True)
        self.assertIn("+ Call for {owner}: {purpose}", diff)
        v1 = OS.versions(self.db)[-1]["id"]
        self.c.post(f"/admin/calls/outgoing-script/{v1}/restore", data={"csrf_token": tok})
        cur = OS.current(self.db)
        self.assertEqual((cur["version"], cur["source"], cur["system_prompt"]), (3, "rollback", OS.DEFAULT_PROMPT))
        actions = [r["action"] for r in self.db.query("SELECT action FROM audit_log WHERE action LIKE 'outgoing_script.%'")]
        self.assertEqual(len(actions), 2)

    def test_settings_page_and_new_contact_form(self):
        page = self.c.get("/admin/settings").get_data(as_text=True)
        for text in ("Let Dante place calls", "The phone voice&#39;s name", "Opening words: introduction set to Never", "Calling hours start",
                     "Tries in all when nobody answers", "New contacts may be called"):
            self.assertIn(text, page)
        form = self.c.get("/admin/contacts/new").get_data(as_text=True)
        self.assertNotRegex(form, r'name="may_call" checked')


# --- C2: place_call, approvals, cancel, expiry -------------------------------------------------------------

from unittest import mock  # noqa: E402

from agentline_bridge import billing, outgoing_calls as OC  # noqa: E402

ANN = "+15045550130"
NEW = "+15045550199"


class FakeDial:
    def __init__(self):
        self.posts, self.responses = [], []

    def __call__(self, cfg, path, payload):
        self.posts.append((path, payload))
        if self.responses:
            return self.responses.pop(0)
        return 200, {"id": f"call_t{len(self.posts):04d}", "status": "initiated"}, None


class CallBase(TG.Base):
    def setUp(self):
        super().setUp()
        self.cfg.outgoing_calls_enabled = True
        self.dial = FakeDial()
        for target, fake in ((OC, "agentline_post"),):
            p = mock.patch.object(target, fake, self.dial)
            p.start()
            self.addCleanup(p.stop)
        self.balance = {"ok": True, "data": {"balance": 20.0, "plan": None, "trial": None}}
        p = mock.patch.object(billing, "account", lambda cfg, refresh=False: self.balance)
        p.start()
        self.addCleanup(p.stop)
        self.ann = C.create(self.db, {"name": "Ann Lee", "phones": [ANN], "may_call": True}, "admin:john")

    def place(self, **kw):
        args = {"contact_id": self.ann["id"], "purpose": "Confirm Friday dinner.", "brief": "Tacos at 7."}
        args.update(kw)
        return self.tool("place_call", **{k: v for k, v in args.items() if v is not None})

    def out_events(self):
        return [e for e in self.events() if "outgoingCallId" in e]


class PlaceCall(CallBase):
    def test_active_may_call_dials_at_once(self):
        r = self.place()
        self.assertFalse(r["isError"], r)
        res = r["structuredContent"]
        self.assertEqual(res["status"], "dialling")
        path, payload = self.dial.posts[0]
        self.assertEqual(path, "/v1/calls")
        self.assertEqual(payload["to_number"], ANN)
        self.assertEqual(payload["initial_greeting"], "Hi Ann, this is Damon, John's AI assistant. I'm calling for "
                                                      "John, and this call is transcribed.")
        self.assertIn("Why you are calling: Confirm Friday dinner.", payload["system_prompt"])
        self.assertIn("Tacos at 7.", payload["system_prompt"])
        self.assertNotIn("speech_language", payload)
        row = OC.get(self.db, res["outgoingCallId"])
        self.assertEqual((row["status"], row["tries"], row["script_version"]), ("in_call", 1, 1))
        t = self.db.one("SELECT * FROM outgoing_call_tries")
        self.assertEqual((t["call_id"], t["status"], t["cost_cents"]), (res["callId"], "in_progress", 120))
        self.assertEqual(self.outbox("admin_notice"), [])  # nothing for John
        again = self.place()
        self.assertEqual(again["structuredContent"]["error"], "already_requested")

    def test_disabled_and_hidden(self):
        self.cfg.outgoing_calls_enabled = False
        names = [t["name"] for t in self.mcp.tools()]
        self.assertNotIn("place_call", names)
        self.assertEqual(OC.CallRefused, OC.CallRefused)
        with self.assertRaises(OC.CallRefused) as e:
            OC.place_call(self.db, self.cfg, contact_id=self.ann["id"], purpose="x")
        self.assertEqual(e.exception.code, "disabled")
        self.cfg.outgoing_calls_enabled = True
        self.assertIn("place_call", [t["name"] for t in self.mcp.tools()])

    def test_refusals(self):
        for kw, code in (({"purpose": ""}, "invalid"), ({"language": "Spanish"}, "invalid"),
                         ({"contact_id": "ct_nope"}, "no_contact"), ({"to": "+15045550888"}, "invalid")):
            self.assertEqual(self.place(**kw)["structuredContent"]["error"], code, kw)
        for status, code in (("opt_out", "opted_out"), ("reject", "contact_not_allowed"), ("drop", "contact_not_allowed")):
            self.db.execute("UPDATE contacts SET status=? WHERE id=?", (status, self.ann["id"]))
            self.assertEqual(self.place()["structuredContent"]["error"], code)
        self.db.execute("UPDATE contacts SET status='active' WHERE id=?", (self.ann["id"],))
        self.cfg.private_block = ["4111-2222 | gate code"]
        r = self.place(brief="The gate code is 4111-2222.")
        self.assertEqual(r["structuredContent"]["error"], "private_detail")
        self.assertEqual(self.dial.posts, [])

    def test_language_passed(self):
        self.place(language="es-419")
        self.assertEqual(self.dial.posts[0][1]["speech_language"], "es-419")


class Holds(CallBase):
    def held(self, **kw):
        r = self.place(**kw)
        self.assertFalse(r["isError"], r)
        res = r["structuredContent"]
        self.assertEqual(res["status"], "held", res)
        return res

    def test_pending_held_then_approved_by_text(self):
        self.db.execute("UPDATE contacts SET status='pending' WHERE id=?", (self.ann["id"],))
        res = self.held()
        self.assertEqual(res["holdReasons"], ["the contact is still Pending"])
        self.assertEqual(self.dial.posts, [])
        notice = " ".join(r["body"] for r in self.outbox("admin_notice"))  # long notices go out in parts
        code = OC.get(self.db, res["outgoingCallId"])["code"]
        self.assertIn(f"APPROVED {code}", notice)
        self.assertIn("wants Damon to call Ann Lee", notice)
        self.assertEqual(self.text_in(TG.OWNER, f"APPROVED {code}"), "admin_command")
        self.assertIn("Damon is calling now", self.outbox("admin_reply")[-1]["body"])
        self.assertEqual(len(self.dial.posts), 1)
        row = OC.get(self.db, res["outgoingCallId"])
        self.assertEqual((row["status"], row["decided_by"]), ("in_call", "owner-text"))
        self.assertEqual(C.get(self.db, self.ann["id"])["status"], "pending")  # one call, not the person
        ev = self.out_events()
        self.assertEqual([e["stage"] for e in ev], ["approved"])
        self.assertTrue(ev[0]["callId"])

    def test_may_call_off_declined_by_text(self):
        self.db.execute("UPDATE contacts SET may_call=? WHERE id=?", (False, self.ann["id"]))
        res = self.held()
        self.assertEqual(res["holdReasons"], ["you haven't allowed calls to this contact"])
        code = OC.get(self.db, res["outgoingCallId"])["code"]
        self.text_in(TG.OWNER, f"REJECT {code}")
        self.assertEqual(OC.get(self.db, res["outgoingCallId"])["status"], "declined")
        self.assertEqual([e["stage"] for e in self.out_events()], ["declined"])
        self.assertEqual(self.dial.posts, [])
        self.assertFalse(C.get(self.db, self.ann["id"])["may_call"])

    def test_bare_number_becomes_contact_on_approval(self):
        res = self.held(contact_id=None, to=NEW, name="Pat Doe")
        self.assertIn("the number isn't one of your contacts", res["holdReasons"])
        self.assertIsNone(self.contact(NEW))  # not added until John approves
        row = OC.approve(self.db, self.cfg, res["outgoingCallId"], "admin:john")
        c = self.contact(NEW)
        self.assertEqual((c["name"], c["status"], c["may_call"]), ("Pat Doe", "active", False))
        self.assertEqual((row["contact_id"], row["status"]), (c["id"], "in_call"))
        self.assertEqual(self.dial.posts[0][1]["initial_greeting"],
                         "Hi Pat, this is Damon, John's AI assistant. I'm calling for John, and this call is transcribed.")

    def test_outside_hours_approved_any_time(self):
        self.cfg.call_out_follow_quiet_hours = False
        self.cfg.call_out_start = self.cfg.call_out_end = "00:00"
        self.assertTrue(OC.in_calling_hours(self.cfg))
        now = time.localtime()
        h = (now.tm_hour + 2) % 24
        self.cfg.call_out_start, self.cfg.call_out_end = f"{h:02d}:00", f"{(h + 1) % 24:02d}:00"
        res = self.held()
        self.assertEqual(res["holdReasons"], ["it's outside calling hours"])
        OC.approve(self.db, self.cfg, res["outgoingCallId"], "admin:john")
        self.assertEqual(len(self.dial.posts), 1)

    def test_owner_follows_quiet_hours_exemption(self):
        self.cfg.quiet_hours_enabled = True
        self.cfg.quiet_start, self.cfg.quiet_end = "00:00", "23:59"
        self.assertFalse(OC.in_calling_hours(self.cfg, self.ann))
        self.assertTrue(OC.in_calling_hours(self.cfg, C.get(self.db, self.owner["id"])))

    def test_daily_limit_and_spending_cap_and_balance(self):
        self.cfg.call_out_per_day = 1
        self.place()
        self.db.execute("UPDATE outgoing_calls SET status='done'")
        res = self.held()
        self.assertIn("Dante has reached the daily call limit", res["holdReasons"])
        self.db.execute("UPDATE outgoing_calls SET status='done'")
        self.cfg.call_out_per_day = 10
        self.cfg.call_out_daily_cap = 2.0  # 1.20 spent + 1.20 more > 2.00
        res = self.held()
        self.assertEqual(res["holdReasons"], ["it could go over the daily spending cap"])
        self.assertIn("Add funds first: https://agentline.cloud/dashboard",
                      " ".join(r["body"] for r in self.outbox("admin_notice")))
        self.db.execute("UPDATE outgoing_calls SET status='done'")
        self.cfg.call_out_daily_cap = 50.0
        self.balance = {"ok": True, "data": {"balance": 0.40, "plan": None, "trial": None}}
        res = self.held()
        self.assertEqual(res["holdReasons"], ["AgentLine's balance is too low"])
        self.db.execute("UPDATE outgoing_calls SET status='done'")
        self.balance = {"ok": True, "data": {"balance": 0.40, "plan": {"minutes_remaining": 30}, "trial": None}}
        self.assertEqual(self.place()["structuredContent"]["status"], "dialling")

    def test_agentline_402_holds_for_funds(self):
        self.dial.responses = [(402, {"detail": "Insufficient balance"}, "Insufficient balance")]
        res = self.held()
        self.assertEqual(res["holdReasons"], ["AgentLine's balance is too low"])
        self.assertIsNone(self.db.one("SELECT id FROM outgoing_call_tries"))  # nothing was spent
        self.assertEqual(OC.get(self.db, res["outgoingCallId"])["tries"], 0)
        self.dial.responses = [(402, {}, "Insufficient balance")]
        row = OC.approve(self.db, self.cfg, res["outgoingCallId"], "admin:john")
        self.assertEqual(row["status"], "failed")
        self.assertEqual([e["stage"] for e in self.out_events()], ["failed"])
        self.assertIn("couldn't be placed", self.outbox("admin_reply")[-1]["body"])

    def test_other_dial_failure_refused(self):
        self.dial.responses = [(400, {"detail": "agent has no number"}, "agent has no number")]
        r = self.place()
        self.assertEqual(r["structuredContent"]["error"], "call_failed")
        self.assertEqual(self.db.one("SELECT status FROM outgoing_calls")["status"], "failed")

    def test_private_hold(self):
        self.cfg.private_hold = ["555-0142 | home phone"]
        res = self.held(brief="Call John at home: 555-0142.")
        self.assertEqual(res["holdReasons"], ["the notes contain your private detail: home phone"])
        self.db.execute("UPDATE contacts SET may_share_private=? WHERE id=?", (True, self.ann["id"]))
        self.db.execute("UPDATE outgoing_calls SET status='done'")
        self.assertEqual(self.place(brief="Call John at home: 555-0142.")["structuredContent"]["status"], "dialling")

    def test_cancel_and_expiry(self):
        self.db.execute("UPDATE contacts SET may_call=? WHERE id=?", (False, self.ann["id"]))
        res = self.held()
        r = self.tool("cancel_call", outgoingCallId=res["outgoingCallId"])
        self.assertEqual(r["structuredContent"]["status"], "cancelled")
        self.assertIsNone(OC.approve(self.db, self.cfg, res["outgoingCallId"], "admin:john"))
        self.assertEqual(self.tool("cancel_call", outgoingCallId=res["outgoingCallId"])["structuredContent"]["error"],
                         "not_open")
        res = self.held()
        self.db.execute("UPDATE outgoing_calls SET expires_at=? WHERE id=?", (int(time.time()) - 1, res["outgoingCallId"]))
        self.assertEqual(OC.expire_due(self.db, self.cfg), 1)
        self.assertEqual(OC.get(self.db, res["outgoingCallId"])["status"], "expired")
        self.assertEqual([e["stage"] for e in self.out_events()], ["expired"])

    def test_cancel_live_call_hangs_up(self):
        res = self.place()["structuredContent"]
        r = self.tool("cancel_call", outgoingCallId=res["outgoingCallId"])
        self.assertEqual(r["structuredContent"]["status"], "hangup_requested")
        self.assertEqual(self.dial.posts[-1][0], f"/v1/calls/{res['callId']}/hangup")

    def test_status_changed_while_waiting(self):
        self.db.execute("UPDATE contacts SET may_call=? WHERE id=?", (False, self.ann["id"]))
        res = self.held()
        self.db.execute("UPDATE contacts SET status='opt_out' WHERE id=?", (self.ann["id"],))
        row = OC.approve(self.db, self.cfg, res["outgoingCallId"], "admin:john")
        self.assertEqual(row["status"], "refused")
        self.assertEqual(self.dial.posts, [])


class ApprovalsPage(TG.Panel):
    test_approvals_page_and_buttons = test_status_change_in_edit_form_resolves = None

    def test_held_call_listed_and_approved(self):
        self.cfg.outgoing_calls_enabled = True
        dial = FakeDial()
        for target, attr, fake in ((OC, "agentline_post", dial),
                                   (billing, "account", lambda cfg, refresh=False: {"ok": False})):
            p = mock.patch.object(target, attr, fake)
            p.start()
            self.addCleanup(p.stop)
        res = OC.place_call(self.db, self.cfg, to=NEW, name="Pat Doe", purpose="Ask about <b>Saturday</b>",
                            brief="Bring chairs.")
        page = self.c.get("/admin/approvals").get_data(as_text=True)
        self.assertIn("Ask about &lt;b&gt;Saturday&lt;/b&gt;", page)
        self.assertIn("Pat Doe", page)
        self.c.post(f"/admin/approvals/calls/{res['outgoingCallId']}/approve",
                    data={"csrf_token": self.tok("/admin/approvals")})
        self.assertEqual(OC.get(self.db, res["outgoingCallId"])["status"], "in_call")
        self.assertEqual(len(dial.posts), 1)
        self.assertIn("None.", self.c.get("/admin/approvals").get_data(as_text=True))
