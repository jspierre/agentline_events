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
