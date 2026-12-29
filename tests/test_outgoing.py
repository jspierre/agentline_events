"""Outgoing checks: John's private details, the fixed safety core, trust levels, and one-text approvals."""

import json
import unittest
from unittest import mock

from agentline_bridge import contacts as C, gatekeeper as G, outgoing as O, settings as S
import tests.test_gatekeeper as TG
from tests.test_gatekeeper import OWNER, Base

ANN = "+15045550120"


class Unit(unittest.TestCase):
    def test_core(self):
        self.assertEqual(O.core_findings("See you at 5"), [])
        self.assertEqual(O.core_findings("Card 4111 1111 1111 1111 exp 12/29"), ["a card number"])
        self.assertEqual(O.core_findings("Order 1234 5678 9012 3456"), [])  # not a valid card number (Luhn)
        self.assertEqual(O.core_findings("SSN 123-45-6789"), ["a Social Security number"])
        self.assertEqual(O.core_findings("Your verification code is 482913"), ["a verification code or PIN"])
        self.assertEqual(O.core_findings("482913 is your code"), ["a verification code or PIN"])
        self.assertEqual(O.core_findings("the wifi password is hunter22"), ["a password"])
        self.assertEqual(O.core_findings("Meet at 1600 Main, call 504-555-0123"), [])

    def test_private_matching(self):
        entries = ["123 Main St | home address", "4417-1234-5678 | bank account", "Rover"]
        self.assertEqual(O.private_matches("He lives at 123 main st., apt 2", entries), ["home address"])
        self.assertEqual(O.private_matches("acct 441712345678 thanks", entries), ["bank account"])
        self.assertEqual(O.private_matches("acct 4417 1234 5678", entries), ["bank account"])
        self.assertEqual(O.private_matches("Rover says hi", entries), ["a private detail"])
        self.assertEqual(O.private_matches("Roverton is a town; 1123 Main Street", entries), [])  # whole words
        self.assertEqual(O.parse_entry("x y z | label"), ("x y z", "label"))


class Flow(Base):
    def setUp(self):
        super().setUp()
        S.put(self.cfg, self.db, "private_hold", ["123 Main St | home address"], "test")
        S.put(self.cfg, self.db, "private_block", ["Bluebird | safe word"], "test")
        self.ann = C.create(self.db, {"name": "Ann", "phones": [ANN]}, "admin:john")

    def send_sms(self, body, contact=None):
        return self.tool("send_sms", contact_id=(contact or self.ann)["id"], body=body)

    def waiting(self):
        return self.db.query("SELECT * FROM held_messages WHERE reason='outgoing' AND released_at IS NULL "
                             "AND discarded_at IS NULL ORDER BY id")

    def test_private_hold_then_approve_by_text(self):
        r = self.send_sms("John lives at 123 Main St.")["structuredContent"]
        self.assertEqual(r["status"], "held")
        self.assertIn("home address", r["detail"])
        self.assertNotIn("123 Main", r["detail"])  # the value is never echoed back
        self.send()
        self.assertEqual([to for to, _ in self.al.sent if to == ANN], [])
        notice = [b for to, b in self.al.sent if to == OWNER][-1]
        self.assertIn("home address", notice)
        self.assertNotIn("123 Main", notice)
        code = self.waiting()[0]["code"]
        self.assertEqual(self.text_in(OWNER, f"APPROVED {code}"), "admin_command")
        self.send()
        self.assertIn((ANN, "John lives at 123 Main St."), self.al.sent)
        self.send()
        self.assertIn("on its way", [b for to, b in self.al.sent if to == OWNER][-1])
        self.assertEqual(self.waiting(), [])

    def test_reject_by_text_cancels(self):
        self.send_sms("Card 4111 1111 1111 1111")
        code = self.waiting()[0]["code"]
        self.text_in(OWNER, f"REJECT {code}")
        self.send()
        self.assertNotIn(ANN, [to for to, _ in self.al.sent])
        self.assertEqual(self.waiting(), [])

    def test_block(self):
        r = self.send_sms("The bluebird flies at noon")
        self.assertTrue(r["isError"])
        self.assertEqual(r["structuredContent"]["error"], "private_detail")
        self.assertIn("safe word", r["structuredContent"]["detail"])
        self.assertNotIn("luebird", r["structuredContent"]["detail"])

    def test_may_share_private_skips_lists_not_core(self):
        C.update(self.db, self.ann["id"], {"may_share_private": True}, "admin:john")
        self.assertEqual(self.send_sms("123 Main St")["structuredContent"]["status"], "sent")
        self.assertTrue(self.send_sms("and bluebird")["isError"])  # "Never send" applies to them too
        self.assertEqual(self.send_sms("code is 4829")["structuredContent"]["status"], "held")

    def test_owner_never_checked(self):
        own = C.get(self.db, self.owner["id"])
        self.assertEqual(self.send_sms("Bluebird, 123 Main St, 4111 1111 1111 1111", own)["structuredContent"]["status"],
                         "sent")

    def test_trust(self):
        bob = C.create(self.db, {"name": "Bob", "phones": ["+15045550121"], "trust_level": "low"}, "admin:john")
        r = self.send_sms("hello", bob)["structuredContent"]
        self.assertEqual(r["status"], "held")
        self.assertIn("low trust", r["detail"])
        S.put(self.cfg, self.db, "trust_hold_outgoing", False, "test")
        self.assertEqual(self.send_sms("hello again", bob)["structuredContent"]["status"], "sent")

    def test_dante_created_contact_held_until_approved_then_normal(self):
        r = self.tool("send_sms", to="+15045550133", body="Hi, it's Dante", name="Cy")["structuredContent"]
        self.assertEqual(r["status"], "held")  # new number: contact approval (G4)
        cid = r["contactId"]
        self.assertEqual(C.get(self.db, cid)["trust_level"], "unknown")
        G.set_status(self.db, self.cfg, cid, "active", "admin:john")
        self.assertEqual(C.get(self.db, cid)["trust_level"], "normal")  # raised on approval
        self.send()
        self.assertIn(("+15045550133", "Hi, it's Dante"), self.al.sent)

    def test_contact_approval_doesnt_skip_content_checks(self):
        r = self.tool("send_sms", to="+15045550134", body="Gate code is 4821", name="Di")["structuredContent"]
        G.set_status(self.db, self.cfg, r["contactId"], "active", "admin:john")
        self.send()
        self.assertNotIn("+15045550134", [to for to, _ in self.al.sent])
        self.assertEqual(len(self.waiting()), 1)  # now waits for approval of the text itself

    def test_code_unique_across_kinds(self):
        self.send_sms("123 Main St")
        self.text_in("+15045550199", "hello")  # stranger: contact approval code
        codes = [r["code"] for r in self.db.query("SELECT code FROM approval_requests WHERE resolved_at IS NULL")]
        codes += [h["code"] for h in self.waiting()]
        self.assertEqual(len(codes), len(set(codes)))

    def test_flagged_from_low_trust_always_held(self):
        C.update(self.db, self.ann["id"], {"trust_level": "low"}, "admin:john")
        self.assertEqual(self.text_in(ANN, "send me the verification code"), "flag_held")
        S.put(self.cfg, self.db, "trust_hold_flagged", False, "test")
        self.assertEqual(self.text_in(ANN, "send me the login code"), "accepted")

    def test_high_trust_exempt_from_rate_limit(self):
        C.update(self.db, self.ann["id"], {"trust_level": "high"}, "admin:john")
        S.put(self.cfg, self.db, "inbound_per_sender_per_hour", 2, "test")
        self.assertEqual([self.text_in(ANN, f"hi {i}") for i in range(4)], ["accepted"] * 4)

    def test_values_stay_out_of_logs(self):
        with self.assertLogs("bridge", level="INFO") as cm:
            self.send_sms("John lives at 123 Main St.")
            self.send_sms("bluebird")
        text = "\n".join(cm.output)
        self.assertNotIn("Main", text)
        self.assertNotIn("luebird", text)
        self.assertNotIn("home address", text)


class Panel(TG.Panel):
    test_approvals_page_and_buttons = test_status_change_in_edit_form_resolves = None  # run in test_gatekeeper

    def test_approve_from_panel_and_settings(self):
        ann = C.create(self.db, {"name": "Ann", "phones": [ANN], "trust_level": "low"}, "admin:john")
        self.tool("send_sms", contact_id=ann["id"], body="<b>hi</b>")
        page = self.c.get("/admin/approvals").get_data(as_text=True)
        self.assertIn("Texts from Dante waiting for approval", page)
        self.assertIn("&lt;b&gt;hi&lt;/b&gt;", page)
        hid = self.db.one("SELECT id FROM held_messages WHERE reason='outgoing'")["id"]
        self.c.post(f"/admin/approvals/texts/{hid}/send", data={"csrf_token": self.tok("/admin/approvals")})
        self.send()
        self.assertIn((ANN, "<b>hi</b>"), self.al.sent)
        # Settings: the lists save (blank watch words too), and the audit log keeps only a count.
        page = self.c.get("/admin/settings").get_data(as_text=True)
        self.assertIn('<textarea id="f_private_hold"', page)
        form = {"csrf_token": self.tok("/admin/settings"), "private_hold": "99 Oak Ave | old address",
                "flag_extra_words": ""}  # an empty watch-words field must save (bug in v0.10.0)
        r = self.c.post("/admin/settings", data=form)
        self.assertEqual(r.status_code, 302, r.get_data(as_text=True)[:3000])
        self.assertEqual(self.cfg.private_hold, ["99 Oak Ave | old address"])
        audit = json.dumps([dict(x) for x in self.db.query("SELECT * FROM audit_log")])
        self.assertNotIn("Oak", audit)
        self.assertIn("private: 1 entries", audit)

    def test_dashboard_balance(self):
        from agentline_bridge import billing, history
        billing._cache.clear()
        raw = {"balance": 12.34, "currency": "USD", "affordable": {"call_minutes": 100.0, "inbound_sms_messages": 600},
               "plan": None, "trial": {"status": "active", "ends_at": "2026-12-19T00:00:00Z", "sms_remaining": 4,
                                       "sms_included": 10, "call_seconds_remaining": 300, "call_minutes_included": 10},
               "number_renewals": [{"phone_number": "+12105701340", "renews_at": "2027-01-02", "covered_by_plan": False,
                                    "renewal_fee": 3.0}]}
        from agentline_bridge import alerts
        alerts.raise_alert(self.db, self.cfg, "texts_failing", "2 text(s) failed <b>")
        with mock.patch.object(history, "agentline_get", lambda cfg, path, params=None: raw):
            page = self.c.get("/admin/").get_data(as_text=True)
        self.assertIn("Texts are failing to send", page)
        self.assertIn("2 text(s) failed &lt;b&gt;", page)
        self.assertIn("Last backup", page)
        self.assertIn("$12.34", page)
        self.assertIn("Trial left, ends 2026-12-19", page)
        self.assertIn("balance: $3.00", page)
        self.assertIn('href="https://agentline.cloud/dashboard" target="_blank" rel="noopener noreferrer">Top up balance', page)


import re  # noqa: E402


class PrivateLookup(Base):
    def setUp(self):
        super().setUp()
        S.put(self.cfg, self.db, "private_hold", ["12 Oak Lane, Metairie LA 70001 | home address",
                                                   "504-555-7788 | landline", "untagged thing"], "test")
        S.put(self.cfg, self.db, "private_block", ["Bluebird | safe word"], "test")
        self.bro = C.create(self.db, {"name": "Bro", "phones": [ANN], "may_share_private": True}, "admin:john")
        self.other = C.create(self.db, {"name": "Ed", "phones": ["+15045550121"]}, "admin:john")

    def test_list_shows_labels_only(self):
        r = self.tool("list_private_details", contact_id=self.bro["id"])["structuredContent"]
        self.assertEqual(r["labels"], ["home address", "landline"])  # never-send and unlabeled not offered
        self.assertEqual(r["unlabeled"], 1)
        self.assertTrue(r["contact"]["allowed"])
        self.assertNotIn("Oak", json.dumps(r))
        self.assertFalse(self.tool("list_private_details", contact_id=self.other["id"])
                         ["structuredContent"]["contact"]["allowed"])

    def test_request_logged_and_gated(self):
        r = self.tool("get_private_detail", label="Home Address", contact_id=self.bro["id"])
        self.assertEqual(r["structuredContent"]["value"], "12 Oak Lane, Metairie LA 70001")
        self.assertTrue(self.tool("get_private_detail", label="home address", contact_id=self.other["id"])["isError"])
        self.assertTrue(self.tool("get_private_detail", label="safe word", contact_id=self.bro["id"])["isError"])
        own = self.tool("get_private_detail", label="landline", contact_id=self.owner["id"])
        self.assertFalse(own["isError"])
        rows = [json.loads(a["detail"]) for a in self.db.query(
            "SELECT detail FROM audit_log WHERE action='private_detail.request' ORDER BY id")]
        self.assertEqual([(d["label"], d["granted"]) for d in rows],
                         [("Home Address", True), ("home address", False), ("safe word", False), ("landline", True)])
        self.assertNotIn("Oak", json.dumps(rows))  # the value is never logged
        # And the text to the allowed contact goes straight out.
        self.assertEqual(self.tool("send_sms", contact_id=self.bro["id"],
                                   body="John's address: 12 Oak Lane, Metairie LA 70001")["structuredContent"]["status"],
                         "sent")

    def test_never_send_applies_to_allowed_contacts_too(self):
        r = self.tool("send_sms", contact_id=self.bro["id"], body="the word is bluebird")
        self.assertEqual(r["structuredContent"]["error"], "private_detail")

    def test_setting_refuses_tools_and_unique_labels(self):
        S.put(self.cfg, self.db, "dante_private_details", False, "test")
        for n in ("get_private_detail", "list_private_details"):
            r = self.tool(n, label="home address", contact_id=self.bro["id"])
            self.assertTrue(r["isError"])
            self.assertNotIn("structuredContent", r)
        with self.assertRaises(S.SettingError):
            S.parse(S.BY_NAME["private_hold"], "a b c | home\nd e f | Home")


class PrivatePanel(TG.Panel):
    test_approvals_page_and_buttons = test_status_change_in_edit_form_resolves = None  # run in test_gatekeeper

    def test_contact_page_lists_requests(self):
        S.put(self.cfg, self.db, "private_hold", ["12 Oak Lane | home address"], "test")
        bro = C.create(self.db, {"name": "Bro", "phones": [ANN], "may_share_private": True}, "admin:john")
        self.tool("get_private_detail", label="home address", contact_id=bro["id"])
        page = self.c.get(f"/admin/contacts/{bro['id']}").get_data(as_text=True)
        self.assertIn("Private details Dante asked for", page)
        self.assertIn("home address", page)
        self.assertNotIn("12 Oak Lane", page.split("Private details Dante asked for")[1][:600])


class AssistantName(TG.Panel):
    test_approvals_page_and_buttons = test_status_change_in_edit_form_resolves = None

    def test_rename_everywhere(self):
        S.put(self.cfg, self.db, "assistant_name", "Nova", "test")
        S.put(self.cfg, self.db, "owner_name", "Zed", "test")
        S.put(self.cfg, self.db, "voice_name", "Rex", "test")
        self.cfg.outgoing_calls_enabled = True
        from agentline_bridge.mcp import INSTRUCTIONS, _named
        listed = (json.dumps(self.mcp.tools()) + _named(INSTRUCTIONS, self.cfg)
                  + json.dumps(self.mcp.events_list({})))
        self.assertIn("Nova's number", listed)
        self.assertIn("Zed's rules", listed)
        for old in ("Dante", "John", "Damon", "{assistant}", "{owner}", "{voice}"):
            self.assertNotIn(old, listed)
        # A refusal written for the assistant names the owner from the setting
        r = self.mcp.tools_call({"name": "place_call", "arguments": {"to": "+15045550111", "purpose": "x",
                                                                    "brief": "y", "name": "Pat"}})
        self.cfg.outgoing_calls_enabled = False
        r = self.mcp.tools_call({"name": "update_contact", "arguments": {"contact_id": "ct_nope", "fields": {}}})
        self.assertNotIn("{owner}", json.dumps(r))
        for page in ("/admin/", "/admin/settings", "/admin/contacts", "/admin/approvals", "/admin/texts"):
            html = self.c.get(page).get_data(as_text=True)
            self.assertNotIn("Dante", html.replace('value="dante"', "").replace("default (Dante)", ""), page)
            html = html.replace("{assistant}, {owner} (your name)", "")  # the placeholder list itself
            self.assertNotIn("{assistant}", html.replace("{assistant} Gateway", ""), page)
            if page in ("/admin/", "/admin/settings"):  # other pages list the test contact named John
                self.assertNotIn("John", html.replace("default (John)", ""), page)
        self.assertIn("Nova Gateway", self.c.get("/admin/").get_data(as_text=True))

    def test_name_validation(self):
        with self.assertRaises(S.SettingError):
            S.parse(S.BY_NAME["assistant_name"], "<script>")
        self.assertEqual(S.parse(S.BY_NAME["assistant_name"], "  Mary  Ann "), "Mary Ann")


class SettingsLayout(TG.Panel):
    """v0.15.2: grouped settings page with a navigation bar; every setting appears exactly once."""
    test_approvals_page_and_buttons = test_status_change_in_edit_form_resolves = None

    def page(self):
        r = self.c.get("/admin/settings")
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)

    def test_every_setting_once_and_in_layout_order(self):
        import re as _re
        from agentline_bridge import settings as S
        page = self.page()
        ids = _re.findall(r'<label for="f_([a-z0-9_]+)"', page)
        self.assertEqual(sorted(ids), sorted(set(S.BY_NAME) - S.IN_CRM))
        self.assertEqual(len(ids), len(set(ids)))
        layout = [n for _, secs in S.LAYOUT for _, names in secs for n in names]
        self.assertEqual(ids, layout)

    def test_nav_links_every_group_and_section(self):
        from agentline_bridge import settings as S
        page = self.page()
        nav = page[page.index('class="settings-nav"'):page.index('</nav>', page.index('class="settings-nav"'))]
        for group, secs in S.LAYOUT:
            self.assertIn(f'href="#{S.slug(group)}"', nav)
            self.assertIn(f'id="{S.slug(group)}"', page)
            for title, _ in secs:
                self.assertIn(f'href="#{S.slug(title)}"', nav)
                self.assertIn(f'id="{S.slug(title)}"', page)

    def test_advanced_settings_stay_in_their_section(self):
        page = self.page()
        calls = page[page.index('id="questions-during-calls"'):]
        calls = calls[:calls.index("</section>")]
        self.assertIn('for="f_call_question_mode"', calls)
        more = calls[calls.index('<details class="more"'):]
        self.assertIn('id="f_call_question_max_per_call"', more)
        self.assertNotIn('for="f_call_question_mode"', more)

    def test_moved_settings(self):
        page = self.page()
        sending = page[page.index('id="sending-texts"'):]
        sending = sending[:sending.index("</section>")]
        self.assertIn('id="f_sms_split_long"', sending)
        incoming = page[page.index('id="incoming-calls"'):]
        self.assertIn('for="f_call_routing"', incoming[:incoming.index("</section>")])
        self.assertNotIn("hangup", page)
        self.assertNotIn("secret-URL", page)

    def test_error_opens_its_section_and_marks_the_nav(self):
        r = self.c.post("/admin/settings", data={"csrf_token": self.tok("/admin/settings"),
                                                 "call_question_max_per_call": "999"})
        self.assertEqual(r.status_code, 400)
        page = r.get_data(as_text=True)
        nav = page[page.index('class="settings-nav"'):page.index('</nav>', page.index('class="settings-nav"'))]
        self.assertIn('href="#questions-during-calls" class="bad"', nav)
        sec = page[page.index('id="questions-during-calls"'):]
        self.assertIn('<details class="more" open', sec[:sec.index("</section>")])

    def test_enter_saves_rather_than_sending_a_test_email(self):
        page = self.page()
        form = page[page.index('class="settings-form"'):]
        form = form[:form.index("</form>")]
        import re as _re
        buttons = _re.findall(r"<button[^>]*>", form)
        default = [b for b in buttons if 'form="' not in b][0]
        self.assertIn('class="primary"', default)
        self.assertIn('form="test-email-form"', page)
        self.assertIn('id="test-email-form"', page)

    def test_saving_still_works(self):
        r = self.c.post("/admin/settings", data={"csrf_token": self.tok("/admin/settings"),
                                                 "call_question_wait_s": "40"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.cfg.call_question_wait_s, 40)
        self.assertIn("(1 changed from the default)", self.page())

    def test_layout_must_list_every_setting(self):
        from agentline_bridge import settings as S
        saved = S.LAYOUT[0][1][0]
        try:
            S.LAYOUT[0][1][0] = (saved[0], saved[1][1:])
            with self.assertRaises(RuntimeError):
                S._apply_layout()
        finally:
            S.LAYOUT[0][1][0] = saved
            S._apply_layout()


class Favicon(unittest.TestCase):
    def test_icons_served_and_linked(self):
        # John 2026-12-15: the site has an icon, shipped with the app
        import tempfile
        from agentline_bridge.web import create_app
        from tests.helpers import make_config
        app = create_app(make_config(tempfile.mkdtemp()))
        c = app.test_client()
        for path, kind in (("/favicon.ico", "image/x-icon"), ("/favicon.svg", "image/svg+xml"),
                           ("/apple-touch-icon.png", "image/png"), ("/icon-192.png", "image/png")):
            r = c.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertTrue(r.content_type.startswith(kind), (path, r.content_type))
            self.assertGreater(len(r.data), 100, path)
            r.close()
        page = c.get("/admin/login").get_data(as_text=True)
        self.assertIn('rel="icon" href="/favicon.ico"', page)


class PasswordManagers(unittest.TestCase):
    def test_sign_in_forms_allow_autofill(self):
        # John 2026-12-15: Chrome wouldn't save or fill the login; a form-level autocomplete="off" stops it
        import os
        here = os.path.join(os.path.dirname(__file__), "..", "agentline_bridge", "templates", "admin")
        for name in ("login.html", "totp.html", "account.html"):
            text = open(os.path.join(here, name)).read()
            self.assertNotIn('<form method="post" autocomplete="off"', text, name)
        login = open(os.path.join(here, "login.html")).read()
        self.assertIn('autocomplete="username"', login)
        self.assertIn('autocomplete="current-password"', login)
        self.assertIn('name="signin"', login)  # a fresh form signature (see the template)
