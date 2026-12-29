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
        self.assertEqual(len(self.db.query("SELECT id FROM outgoing_calls")), 2)      # kept as long as conversations
        self.cfg.conversation_keep_days = 30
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

    def test_default_says_to_ask_when_they_agree(self):
        # John 2026-12-15: the voice said "let me save that" and went quiet instead of asking Dante.
        self.assertIn("ask {assistant} in that same turn", OS.DEFAULT_PROMPT)
        self.assertEqual(OS.check(OS.DEFAULT_PROMPT), OS.DEFAULT_PROMPT)

    def test_settings_page_and_new_contact_form(self):
        page = self.c.get("/admin/settings").get_data(as_text=True)
        for text in ("Let Dante place calls", "Phone voice&#39;s name (AgentLine agent)", "Chat assistant&#39;s name (ChatGPT)", "Opening words: introduction set to Never", "Calling hours start",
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
        from agentline_bridge import call_scripts
        p = mock.patch.object(call_scripts, "agentline_call", lambda *a, **k: None)   # tests never reach AgentLine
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
        for n in ("place_call", "check_call", "cancel_call"):
            r = self.mcp.tools_call({"name": n, "arguments": {"contact_id": self.ann["id"], "purpose": "x"}})
            self.assertTrue(r["isError"])
            self.assertIn("switched outgoing calls on", str(r))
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
        self.assertEqual(self.dial.posts[-1], (f"/v1/calls/{res['callId']}/hangup", None))  # no body, as AgentLine's guide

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


# --- C3: results, retries, the longest call, return calls, questions on Dante's calls ----------------------

import json as _json  # noqa: E402

from agentline_bridge import agentline, call_questions as Q, call_scripts as CS, history  # noqa: E402

TALK = [{"role": "agent", "text": "Hi Ann, this is Damon."}, {"role": "human", "text": "Hi! Friday works."}]
VM = [{"role": "human", "text": "Leave a message at the tone."}, {"role": "agent", "text": "Hi, it's Damon..."}]


class Results(CallBase):
    def setUp(self):
        super().setUp()
        self.facts = []
        p = mock.patch.object(CS, "agentline_call", lambda cfg, m, path, payload=None, params=None:
                              self.facts.append((m, payload or params)))
        p.start()
        self.addCleanup(p.stop)

    def placed(self):
        res = self.place()["structuredContent"]
        self.assertEqual(res["status"], "dialling", res)
        return res

    def end(self, call_id, etype="call.completed", status="completed", transcript=None, reason=None, duration=81,
            eid=None):
        self.n += 1
        env = {"call_id": call_id, "status": status, "direction": "outbound", "from_number": "+12105550000",
               "to_number": ANN, "duration_seconds": duration, "transcript": transcript or [],
               "event_id": eid or f"evt_end{self.n}", "agent_id": "agt_test", "event_type": etype}
        if reason:
            env["reason"] = reason
        raw = _json.dumps(env).encode()
        status_code, _ = agentline.handle_webhook(self.db, self.cfg, {"X-Webhook-Signature": TG.sign(raw)}, raw,
                                                  "127.0.0.1")
        self.assertEqual(status_code, 200)
        return self.db.one("SELECT outcome FROM webhook_receipts WHERE provider_event_id=?", (env["event_id"],))["outcome"]

    def latest_call_id(self, oc_id):
        return self.db.one("SELECT call_id FROM outgoing_call_tries WHERE outgoing_call_id=? ORDER BY try_no DESC",
                           (oc_id,))["call_id"]

    def test_answered_routing_email_and_dante(self):
        self.db.execute("UPDATE contacts SET introduction_needed='full' WHERE id=?", (self.ann["id"],))
        self.cfg.call_out_routing = "both"
        res = self.placed()
        self.assertEqual(self.end(res["callId"], transcript=TALK), "outgoing_answered")
        row = OC.get(self.db, res["outgoingCallId"])
        self.assertEqual((row["status"], row["result"], row["cost_cents"]), ("done", "answered", 24))  # 2 min
        self.assertEqual(C.get(self.db, self.ann["id"])["introduction_needed"], "none")
        ev = self.events()
        stages = [e.get("stage") for e in ev if "stage" in e]
        self.assertEqual(stages, ["completed"])
        tr = [e for e in ev if e.get("outgoingCallId") and "transcript" in e][0]
        self.assertEqual((tr["direction"], tr["to"], tr["purpose"]), ("outbound", ANN, "Confirm Friday dinner."))
        self.assertIn("flags", tr)
        mail = self.db.one("SELECT subject, body FROM email_outbox WHERE kind='call.outgoing'")
        self.assertEqual("Damon's call to Ann Lee (1 min 21 s)", mail["subject"])
        self.assertIn("Ann Lee: Hi! Friday works.", mail["body"])
        self.assertEqual(self.end(res["callId"], transcript=TALK), "outgoing_duplicate")

    def test_same_routing_email_only_dante_gets_stage(self):
        res = self.placed()  # base config routes calls to email
        self.end(res["callId"], transcript=TALK)
        self.assertEqual([e.get("stage") for e in self.events()], ["completed"])
        self.assertIsNotNone(self.db.one("SELECT id FROM email_outbox WHERE kind='call.outgoing'"))

    def test_voicemail_stops(self):
        res = self.placed()
        out = self.end(res["callId"], "call.no-answer", "no-answer", VM, "The call reached voicemail; the agent left a message.", 17)
        self.assertEqual(out, "outgoing_voicemail")
        row = OC.get(self.db, res["outgoingCallId"])
        self.assertEqual((row["status"], row["result"], row["cost_cents"]), ("done", "voicemail", 12))
        self.assertEqual([e.get("stage") for e in self.events()], ["voicemail_left"])
        self.assertEqual(C.get(self.db, self.ann["id"])["last_conversation_at"], None)

    def test_no_answer_retries_then_gives_up(self):
        res = self.placed()
        oc = res["outgoingCallId"]
        for n in (1, 2):
            self.assertEqual(self.end(self.latest_call_id(oc), "call.no-answer", "no-answer", [], None, 0),
                             "outgoing_retry")
            row = OC.get(self.db, oc)
            self.assertEqual(row["status"], "retry_wait")
            self.assertAlmostEqual(row["next_try_at"], time.time() + 30 * 60, delta=5)
            self.assertEqual(OC.run_retries(self.db, self.cfg), 0)  # not due yet
            self.db.execute("UPDATE outgoing_calls SET next_try_at=? WHERE id=?", (int(time.time()) - 1, oc))
            self.assertEqual(OC.run_retries(self.db, self.cfg), 1)
            self.assertEqual(OC.get(self.db, oc)["tries"], n + 1)
        self.assertEqual(self.end(self.latest_call_id(oc), "call.no-answer", "no-answer", [], None, 0),
                         "outgoing_no_answer")
        self.assertEqual(OC.get(self.db, oc)["status"], "done")
        ev = [e for e in self.events() if "stage" in e]
        # Same-second events: compare without order (MySQL and SQLite break ties differently)
        self.assertEqual(sorted(e["stage"] for e in ev), ["no_answer", "retry_scheduled", "retry_scheduled"])
        self.assertIn("Try 2 of 3", " ".join(e["detail"] for e in ev))
        self.assertEqual(len([p for p in self.dial.posts if p[0] == "/v1/calls"]), 3)

    def test_retry_after_voicemail_setting(self):
        self.cfg.call_out_retry_after_voicemail = True
        res = self.placed()
        self.assertEqual(self.end(res["callId"], "call.no-answer", "no-answer", VM, None, 17), "outgoing_retry")

    def test_busy_is_retried(self):
        res = self.placed()
        self.assertEqual(self.end(res["callId"], "call.failed", "busy", [], None, 0), "outgoing_retry")

    def test_retry_waits_for_hours_and_limits(self):
        res = self.placed()
        oc = res["outgoingCallId"]
        self.end(res["callId"], "call.no-answer", "no-answer", [], None, 0)
        self.db.execute("UPDATE outgoing_calls SET next_try_at=? WHERE id=?", (int(time.time()) - 1, oc))
        self.cfg.call_out_follow_quiet_hours = False
        h = (time.localtime().tm_hour + 2) % 24
        self.cfg.call_out_start, self.cfg.call_out_end = f"{h:02d}:00", f"{(h + 1) % 24:02d}:00"
        self.assertEqual(OC.run_retries(self.db, self.cfg), 0)
        self.assertGreater(OC.get(self.db, oc)["next_try_at"], time.time() + 3600)
        self.cfg.call_out_start = self.cfg.call_out_end = "00:00"
        self.db.execute("UPDATE outgoing_calls SET next_try_at=? WHERE id=?", (int(time.time()) - 1, oc))
        self.cfg.call_out_daily_cap = 0.5
        OC.run_retries(self.db, self.cfg)
        row = OC.get(self.db, oc)
        self.assertEqual((row["status"], row["hold_reasons"]), ("held", "spending_cap"))
        OC.approve(self.db, self.cfg, oc, "admin:john")
        self.assertEqual(OC.get(self.db, oc)["tries"], 2)

    def test_opt_out_stops_retries(self):
        res = self.placed()
        self.end(res["callId"], "call.no-answer", "no-answer", [], None, 0)
        self.db.execute("UPDATE contacts SET status='opt_out' WHERE id=?", (self.ann["id"],))
        self.db.execute("UPDATE outgoing_calls SET next_try_at=0")
        OC.run_retries(self.db, self.cfg)
        self.assertEqual(OC.get(self.db, res["outgoingCallId"])["status"], "refused")

    def test_test_line_costs_nothing(self):
        res = self.placed()
        self.n += 1
        env = {"call_id": res["callId"], "status": "completed", "direction": "outbound", "to_number": ANN,
               "duration_seconds": 0, "transcript": TALK, "test": True, "event_id": "evt_testline",
               "agent_id": "agt_test", "event_type": "call.completed"}
        raw = _json.dumps(env).encode()
        agentline.handle_webhook(self.db, self.cfg, {"X-Webhook-Signature": TG.sign(raw)}, raw, "127.0.0.1")
        self.assertEqual(OC.get(self.db, res["outgoingCallId"])["cost_cents"], 0)

    def test_unknown_call_takes_the_usual_path(self):
        self.assertEqual(self.end("call_notours1", transcript=TALK), "emailed")

    def test_longest_call_and_reconcile(self):
        res = self.placed()
        old = int(time.time()) - 11 * 60
        self.db.execute("UPDATE outgoing_call_tries SET started_at=?", (old,))
        OC.enforce_longest(self.db, self.cfg)
        self.assertEqual(self.dial.posts[-1][0], f"/v1/calls/{res['callId']}/hangup")
        self.assertEqual(self.db.one("SELECT status FROM outgoing_call_tries")["status"], "hangup_sent")
        OC.enforce_longest(self.db, self.cfg)  # not asked twice
        self.assertEqual(len([p for p in self.dial.posts if p[0].endswith("/hangup")]), 1)
        self.db.execute("UPDATE outgoing_call_tries SET started_at=?", (old - 3600,))
        got = {"status": "completed", "duration_seconds": 600, "transcript": _json.dumps(TALK)}
        with mock.patch.object(history, "agentline_get", lambda cfg, path, params=None: got):
            OC.enforce_longest(self.db, self.cfg)
        row = OC.get(self.db, res["outgoingCallId"])
        self.assertEqual((row["status"], row["result"], row["cost_cents"]), ("done", "answered", 120))

    def test_return_call_note(self):
        res = self.placed()
        m, payload = self.facts[-1]
        self.assertEqual((m, payload["phone_number"], payload["key"]), ("PUT", ANN, "recent_call"))
        self.assertIn("Damon called this person", payload["value"])
        self.assertIn("Why: Confirm Friday dinner.", payload["value"])
        self.assertIn("carry on with that call", payload["value"])
        self.assertLessEqual(len(payload["value"]), 400)
        self.assertEqual(OC.clear_facts(self.db, self.cfg), 0)
        self.db.execute("UPDATE outgoing_calls SET fact_until=?", (int(time.time()) - 1,))
        self.assertEqual(OC.clear_facts(self.db, self.cfg), 1)
        self.assertEqual(self.facts[-1], ("DELETE", {"phone_number": ANN, "key": "recent_call"}))
        self.assertIsNone(OC.get(self.db, res["outgoingCallId"])["fact_until"])
        self.cfg.call_out_return_days = 0
        n = len(self.facts)
        self.db.execute("UPDATE outgoing_calls SET status='done'")
        self.placed()
        self.assertEqual(len(self.facts), n)

    def test_recent_for_dante(self):
        res = self.placed()
        rec = OC.recent_for_dante(self.db, self.cfg, ANN)
        self.assertEqual((rec[0]["outgoingCallId"], rec[0]["sameNumber"]), (res["outgoingCallId"], True))
        self.assertFalse(OC.recent_for_dante(self.db, self.cfg, "+15045550000")[0]["sameNumber"])


class QuestionsOnOurCalls(CallBase):
    def setUp(self):
        super().setUp()
        self.pushes = []
        for target, attr, fake in ((Q, "push_context", lambda cfg, c, t, d, ctx: self.pushes.append((d, ctx)) or 200),
                                   (CS, "agentline_call", lambda *a, **k: None),
                                   (Q, "_async", lambda fn, *a: fn(*a))):  # no background thread on SQLite
            p = mock.patch.object(target, attr, fake)
            p.start()
            self.addCleanup(p.stop)

    def test_question_uses_callee_and_outgoing_reply(self):
        res = self.place()["structuredContent"]
        env = {"call_id": res["callId"], "turn_id": "turn_q1xxxxxx", "task_id": "turn_q1xxxxxx", "revision": 1,
               "ask": "Can I bring my sister?", "transcript": [], "expires_in_s": 180, "event_id": "evt_q1",
               "agent_id": "agt_test", "event_type": "call.utterance"}
        raw = _json.dumps(env).encode()
        agentline.handle_webhook(self.db, self.cfg, {"X-Webhook-Signature": TG.sign(raw)}, raw, "127.0.0.1")
        q = self.db.one("SELECT * FROM call_questions")
        self.assertEqual((q["from_number"], q["contact_id"]), (ANN, self.ann["id"]))
        self.assertIn("never offer to take a message", q["reply_text"])
        self.assertEqual(Q.fixed_reply(self.cfg, self.db, res["callId"]), q["reply_text"])
        self.assertIn("take a message", Q.fixed_reply(self.cfg))  # incoming calls keep John's reply


# --- C4: dashboard and the Calls page ---------------------------------------------------------------------

class Dashboard(TG.Panel):
    test_approvals_page_and_buttons = test_status_change_in_edit_form_resolves = None

    def test_dashboard_calls_page_and_hangup(self):
        self.cfg.outgoing_calls_enabled = True
        dial = FakeDial()
        for target, attr, fake in ((OC, "agentline_post", dial),
                                   (billing, "account", lambda cfg, refresh=False: {"ok": False}),
                                   (CS, "agentline_call", lambda *a, **k: None)):
            p = mock.patch.object(target, attr, fake)
            p.start()
            self.addCleanup(p.stop)
        page = self.c.get("/admin/").get_data(as_text=True)
        self.assertIn("0 / 10", page)
        self.assertIn("$0.00 / $5.00", page)
        self.assertIn("not subscribed to call.outgoing", page)
        self.assertIn(f"on port {self.cfg.bind_port}", page)
        ann = C.create(self.db, {"name": "Ann Lee", "phones": [ANN], "may_call": True}, "admin:test")
        res = OC.place_call(self.db, self.cfg, contact_id=ann["id"], purpose="Ask about <i>Friday</i>",
                            brief="Short.")
        held = OC.place_call(self.db, self.cfg, to=NEW, name="Pat Doe", purpose="Hello", brief="Hi.")
        page = self.c.get("/admin/").get_data(as_text=True)
        self.assertIn("1 / 10", page)
        calls = self.c.get("/admin/calls").get_data(as_text=True)
        self.assertIn("Ask about &lt;i&gt;Friday&lt;/i&gt;", calls)
        self.assertIn("Hang up", calls)
        self.assertIn("Cancel", calls)
        self.c.post(f"/admin/calls/outgoing/{res['outgoingCallId']}/hangup",
                    data={"csrf_token": self.tok("/admin/calls")})
        self.assertEqual(dial.posts[-1], (f"/v1/calls/{res['callId']}/hangup", None))
        self.c.post(f"/admin/calls/outgoing/{held['outgoingCallId']}/hangup",
                    data={"csrf_token": self.tok("/admin/calls")})
        self.assertEqual(OC.get(self.db, held["outgoingCallId"])["status"], "canceled")
        self.assertEqual(self.c.post("/admin/calls/outgoing/1/hangup").status_code, 400)  # no CSRF token


import tempfile  # noqa: E402
import unittest  # noqa: E402

from tests.helpers import make_config  # noqa: E402


class ToolNames(unittest.TestCase):
    def test_voice_name_comes_from_the_setting(self):
        from agentline_bridge.mcp import McpHandler
        with tempfile.TemporaryDirectory() as d:
            cfg = make_config(d, outgoing_calls_enabled=True, voice_name="Rex", assistant_name="Max")
            h = McpHandler(cfg, mock.Mock(), mock.Mock())
            desc = next(x for x in h.tools() if x["name"] == "place_call")["description"]
            self.assertIn("Have Rex, AgentLine's phone voice", desc)
            self.assertNotIn("{voice}", desc)
            self.assertNotIn("Damon", desc)


class OwnerNameEverywhere(CallBase):
    """Renamed owner: no placeholder and no old name in texts, emails or events (John, 2026-12-15)."""

    def test_no_placeholder_leaks(self):
        self.cfg.owner_name = "Zed"
        self.cfg.approval_notify = "both"
        self.db.execute("UPDATE contacts SET status='pending' WHERE id=?", (self.ann["id"],))
        res = self.place()["structuredContent"]
        OC.decline(self.db, self.cfg, res["outgoingCallId"], "admin:john")
        res = self.place()["structuredContent"]
        self.dial.responses.append((402, {}, None))  # AgentLine: no funds
        OC.approve(self.db, self.cfg, res["outgoingCallId"], "admin:john")
        self.db.execute("UPDATE contacts SET status='opt_out' WHERE id=?", (self.ann["id"],))
        refused = self.place()
        texts = [r["body"] for r in self.db.query("SELECT body FROM sms_outbox")]
        mails = [r["subject"] + r["body"] for r in self.db.query("SELECT subject, body FROM email_outbox")]
        events = [r["data_json"] for r in self.db.query("SELECT data_json FROM events")]
        blob = "\n".join(texts + mails + events) + _json.dumps(refused)
        self.assertIn("Zed declined this call", blob)
        self.assertIn("Zed never has them called", blob)
        for bad in ("{owner}", "{assistant}", "{voice}", "John"):
            self.assertNotIn(bad, blob)


class OwnerFullName(unittest.TestCase):
    def test_owner_full_placeholder(self):
        # John 2026-12-15: {owner} for the first name, {owner_full} for the full name, both in Settings
        cfg = make_config(tempfile.mkdtemp())
        self.assertEqual(cfg.name("{owner} / {owner_full} / {{owner_full}}"), "John / John / {owner_full}")
        cfg.owner_full_name = "John Saint Pierre"
        self.assertEqual(cfg.name("Hi {owner}. This is {owner_full}'s office."),
                         "Hi John. This is John Saint Pierre's office.")
        self.assertEqual(OS.check("Call for {owner_full}: {purpose}\n{brief}"), "Call for {owner_full}: {purpose}\n{brief}")
        from agentline_bridge import settings as S
        spec = {s.name: s for s in S.SETTINGS}["owner_full_name"]
        self.assertEqual(S.parse(spec, "  John   Saint Pierre "), "John Saint Pierre")
        self.assertEqual(S.parse(spec, ""), "")
