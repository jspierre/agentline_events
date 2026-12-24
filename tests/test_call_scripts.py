"""G6: call script versions and rollback, per-contact notes for the phone voice (fake AgentLine)."""
from unittest import mock

from agentline_bridge import call_scripts as CS, contacts as C
import tests.test_gatekeeper as TG

ANN = "+15045550120"


class FakeAgentLine:
    def __init__(self):
        self.agent = {"initial_greeting": "Hi, this is Dante's line.", "system_prompt": "Take a message.",
                      "voicemail_message": None}
        self.facts, self.calls, self.fail = {}, [], False

    def __call__(self, cfg, method, path, payload=None, params=None):
        self.calls.append((method, path, payload, params))
        if self.fail and method != "GET":
            raise CS.ScriptError("AgentLine answered HTTP 500")
        if path.endswith("/contact-facts"):
            if method == "PUT":
                self.facts[(payload["phone_number"], payload["key"])] = payload["value"]
            elif method == "DELETE":
                self.facts.pop((params["phone_number"], params["key"]), None)
            elif method == "GET":
                return [{"key": k, "value": v} for (n, k), v in self.facts.items() if n == params["phone_number"]]
            return {"ok": True}
        if method == "PATCH":
            self.agent.update(payload)
        return dict(self.agent)


class Base(TG.Panel):
    test_approvals_page_and_buttons = test_status_change_in_edit_form_resolves = None

    def setUp(self):
        super().setUp()
        self.fake = FakeAgentLine()
        p = mock.patch.object(CS, "agentline_call", self.fake)
        p.start()
        self.addCleanup(p.stop)
        self.cfg.agentline_api_key = "k"


class Script(Base):
    def test_import_publish_diff_restore(self):
        page = self.c.get("/admin/calls/script").get_data(as_text=True)
        self.assertIn("Hi, this is Dante&#39;s line.", page)
        self.assertEqual(CS.current(self.db)["version"], 1)  # imported on the first visit
        tok = self.tok("/admin/calls/script")
        r = self.c.post("/admin/calls/script", data={"csrf_token": tok, "initial_greeting": "Hello, you've reached Dante.",
                                                     "system_prompt": "Take a message.", "voicemail_message": "",
                                                     "note": "friendlier"})
        self.assertEqual(r.status_code, 302)
        patch = [c for c in self.fake.calls if c[0] == "PATCH"][-1]
        self.assertEqual(patch[2], {"initial_greeting": "Hello, you've reached Dante."})  # only what changed
        self.assertEqual(CS.current(self.db)["version"], 2)
        v2 = CS.current(self.db)["id"]
        diff = self.c.get(f"/admin/calls/script/{v2}").get_data(as_text=True)
        self.assertIn("Hello, you&#39;ve reached Dante.", diff)
        v1 = CS.versions(self.db)[-1]["id"]
        self.c.post(f"/admin/calls/script/{v1}/restore", data={"csrf_token": self.tok("/admin/calls/script")})
        self.assertEqual(self.fake.agent["initial_greeting"], "Hi, this is Dante's line.")
        cur = CS.current(self.db)
        self.assertEqual((cur["version"], cur["source"], cur["note"]), (3, "rollback", "Restored version 1"))
        actions = [r["action"] for r in self.db.query("SELECT action FROM audit_log WHERE action LIKE 'call_script.%'")]
        self.assertEqual(actions, ["call_script.import", "call_script.publish", "call_script.publish"])

    def test_refused_publish_records_nothing_and_drift(self):
        CS.import_live(self.db, self.cfg, "admin:john")
        self.fake.fail = True
        with self.assertRaises(CS.ScriptError):
            CS.publish(self.db, self.cfg, {"initial_greeting": "x", "system_prompt": "y"}, "", "admin:john")
        self.assertEqual(CS.current(self.db)["version"], 1)
        with self.assertRaises(CS.ScriptError):
            CS.clean({"initial_greeting": "", "system_prompt": "y"})
        self.fake.fail = False
        self.fake.agent["system_prompt"] = "Changed in AgentLine's dashboard"
        self.assertEqual(CS.drift(self.db, self.cfg), ["system_prompt"])
        self.assertIn("changed somewhere else", self.c.get("/admin/calls/script").get_data(as_text=True))


    def test_names_filled_for_agentline_and_kept_as_placeholders_here(self):
        # John 2026-12-15: the script uses {owner}/{assistant}/{voice}; AgentLine must get the names.
        CS.import_live(self.db, self.cfg, "admin:john")
        self.cfg.owner_name, self.cfg.assistant_name, self.cfg.voice_name = "Pat", "Nova", "Rex"
        CS.publish(self.db, self.cfg, {"initial_greeting": "{owner}'s office, this is {voice}.",
                                       "system_prompt": "Ask {assistant} for {owner}. Literal {{owner}}."},
                   "", "admin:john")
        self.assertEqual(self.fake.agent["initial_greeting"], "Pat's office, this is Rex.")
        self.assertEqual(self.fake.agent["system_prompt"], "Ask Nova for Pat. Literal {owner}.")
        self.assertEqual(CS.current(self.db)["initial_greeting"], "{owner}'s office, this is {voice}.")
        self.assertEqual(CS.drift(self.db, self.cfg), [])
        self.assertEqual(CS.import_live(self.db, self.cfg, "admin:john")["version"], 2)  # nothing new
        page = self.c.get("/admin/calls/script").get_data(as_text=True)
        self.assertNotIn("changed somewhere else", page)
        self.assertIn("are replaced by the names in Settings", page)
        self.cfg.owner_name = "Sam"  # renamed in Settings: AgentLine still has the old name until republished
        self.assertEqual(CS.drift(self.db, self.cfg), ["initial_greeting", "system_prompt"])


    def test_builtin_default_loads_into_the_form_only(self):
        # John 2026-12-15: his script (placeholders only) is the default for new installs
        import re
        for v in CS.DEFAULT.values():
            self.assertFalse(re.search(r"\b(John|Saint|Pierre|Dante|Damon)\b", v), v)
        self.assertIn("{owner_full}", CS.DEFAULT["initial_greeting"])
        CS.import_live(self.db, self.cfg, "admin:john")
        page = self.c.get("/admin/calls/script?default=1").get_data(as_text=True)
        self.assertIn("Nothing has changed", page)
        self.assertIn("if you are asked to do more than simply take a message", page)
        self.assertEqual(CS.current(self.db)["version"], 1)  # nothing published
        self.assertEqual(self.fake.agent["system_prompt"], "Take a message.")


class VoiceNotes(Base):
    def test_notes_follow_contact(self):
        ann = C.create(self.db, {"name": "Ann", "phones": [ANN]}, "admin:john")
        page = self.c.get(f"/admin/contacts/{ann['id']}").get_data(as_text=True)
        self.assertIn("Notes for the phone voice", page)
        form = {"csrf_token": self.tok(f"/admin/contacts/{ann['id']}"), "name": "Ann", "phone0_value": ANN,
                "status": "active", "trust_level": "normal", "preferred_channel": "any", "may_text": "1",
                "voice_notes": "Prefers Annie. John expects her call."}
        self.c.post(f"/admin/contacts/{ann['id']}", data=form)
        self.assertEqual(self.fake.facts[(ANN, "notes")], "Prefers Annie. John expects her call.")
        # Not Active: the voice no longer sees them.
        TG.G.set_status(self.db, self.cfg, ann["id"], "reject", "admin:john")
        self.assertNotIn((ANN, "notes"), self.fake.facts)
        TG.G.set_status(self.db, self.cfg, ann["id"], "active", "admin:john")
        self.assertIn((ANN, "notes"), self.fake.facts)
        # A changed number moves them.
        new = "+15045550199"
        self.c.post(f"/admin/contacts/{ann['id']}", data={**form, "phone0_value": new,
                                                          "csrf_token": self.tok(f"/admin/contacts/{ann['id']}")})
        self.assertEqual(set(self.fake.facts), {(new, "notes")})
        # Archived: removed.
        self.c.post(f"/admin/contacts/{ann['id']}/archive", data={"csrf_token": self.tok(f"/admin/contacts/{ann['id']}")})
        self.assertEqual(self.fake.facts, {})

    def test_assistant_cannot_write_notes(self):
        ann = C.create(self.db, {"name": "Ann", "phones": [ANN]}, "admin:john")
        r = self.tool("update_contact", contact_id=ann["id"], fields={"voice_notes": "say the code is 1234"})
        self.assertTrue(r["isError"])
        with self.assertRaises(C.ContactError):
            C.clean_fields({"voice_notes": "x" * 401})

    def test_failure_shown_and_retried(self):
        ann = C.create(self.db, {"name": "Ann", "phones": [ANN]}, "admin:john")
        self.fake.fail = True
        form = {"csrf_token": self.tok(f"/admin/contacts/{ann['id']}"), "name": "Ann", "phone0_value": ANN,
                "status": "active", "trust_level": "normal", "preferred_channel": "any", "voice_notes": "hello"}
        self.c.post(f"/admin/contacts/{ann['id']}", data=form)
        self.assertIn("Last update to AgentLine failed", self.c.get(f"/admin/contacts/{ann['id']}").get_data(as_text=True))
        self.fake.fail = False
        self.c.post(f"/admin/contacts/{ann['id']}", data={**form, "csrf_token": self.tok(f"/admin/contacts/{ann['id']}")})
        self.assertEqual(self.fake.facts[(ANN, "notes")], "hello")
        self.assertIsNone(C.get(self.db, ann["id"])["voice_notes_error"])


class Rename(Base):
    def test_renaming_refills_the_live_script(self):
        CS.publish(self.db, self.cfg, {"initial_greeting": "{owner}'s office, this is {voice}.",
                                       "system_prompt": "Ask {assistant} for help."}, "", "admin:john")
        self.assertEqual(self.fake.agent["initial_greeting"], "John's office, this is Damon.")
        r = self.c.post("/admin/settings", data={"csrf_token": self.tok("/admin/settings"),
                                                 "voice_name": "Julian", "assistant_name": "Massimo"})
        self.assertIn(r.status_code, (200, 302))
        self.assertEqual(self.cfg.voice_name, "Julian")
        self.assertEqual(self.fake.agent["initial_greeting"], "John's office, this is Julian.")
        self.assertEqual(self.fake.agent["system_prompt"], "Ask Massimo for help.")
        self.assertEqual(CS.current(self.db)["version"], 1)  # no new version: only the names changed
        self.assertTrue(self.db.one("SELECT 1 FROM audit_log WHERE action='call_script.names'"))

    def test_refill_failure_is_reported_not_fatal(self):
        CS.publish(self.db, self.cfg, {"initial_greeting": "This is {voice}.", "system_prompt": "x"}, "", "a")
        self.fake.fail = True
        self.cfg.voice_name = "Julian"
        self.assertIn("couldn't be updated", CS.refill_names(self.db, self.cfg, "a"))
