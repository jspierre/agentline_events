"""The CRM's client side (v0.34.0): labels, notes, follow-ups, activity, merging, the call button, Google Voice."""
import json
import time
from datetime import timedelta
from unittest import mock

from agentline_bridge import auto_contacts, clients as K, contacts as C, gatekeeper as G, outgoing_calls as OC, settings as S
from agentline_bridge.mcp import McpHandler
from tests.test_crm import CrmBase

ME = "admin:john"


class Base(CrmBase):
    def setUp(self):
        super().setUp()
        self.set_up()
        self.al = self.add("Al Turner", "+15045550111", kind="business", may_call=True)

    def add(self, name, phone=None, actor=ME, **kw):
        return C.create(self.db, {"name": name, "phones": [phone] if phone else [], **kw}, actor)

    def get(self, c):
        return C.get(self.db, c["id"], include_archived=True)

    def page(self, c, more=""):
        return self.text(f"/crm/people/{c['id']}{more}")

    def day(self, n=0):
        return (K.today(self.cfg) + timedelta(days=n)).isoformat()

    def event(self, eid, name, at=None, **data):
        at = at or int(time.time())
        self.db.execute("INSERT INTO events(event_id,source,provider_event_id,name,occurred_at,data_json,received_at) "
                        "VALUES (?,?,?,?,?,?,?)", (eid, "agentline", "p" + eid, name, "x", json.dumps(data), at))

    def tool(self, name, /, **args):
        r = McpHandler(self.cfg, self.db, None).tools_call({"name": name, "arguments": args})
        return r.get("structuredContent") or r


class Labels(Base):
    def test_more_details_open_when_adding(self):
        self.assertIn('<details class="more" open><summary>More details', self.text("/crm/people/new"))

    def test_saved_shown_and_filtered(self):
        bo = self.add("Bo Reed", "+15045550112", stage="lead", tags=["VIP", "Café"])
        r = self.post(f"/crm/people/{self.al['id']}/edit", first_name="Al", last_name="Turner", phone0="5045550111", is_business="1",
                      stage="active", tags="vip, Oak , ", source="referral", source_note="Bo", website="turner.example/shop", tidy="1")
        self.assertEqual(r.status_code, 302)
        al = self.get(self.al)
        self.assertEqual((al["stage"], al["tags"], al["website"]), ("active", ["vip", "Oak"], "https://turner.example/shop"))
        p = self.page(al)
        for t in ("Active client", "Oak", "Referral: Bo", "turner.example/shop"):
            self.assertIn(t, p)
        names = lambda q: [n for n in ("Al Turner", "Bo Reed") if n in self.text("/crm/people?part=1&" + q)]
        self.assertEqual(names("show=s:active"), ["Al Turner"])
        self.assertEqual(names("show=t:Vip"), ["Al Turner", "Bo Reed"])
        self.assertEqual(names("show=t:caf%C3%A9"), ["Bo Reed"])
        self.assertEqual(names("show=t:VI"), [])
        self.assertEqual(names("show=s:nonsense"), ["Al Turner", "Bo Reed"])
        self.assertEqual(self.tool("search_contacts", stage="lead")["contacts"][0]["id"], bo["id"])

    def test_bad_website_keeps_the_form(self):
        for bad in ("javascript:alert(1)", "not a site", 'x.example/"><b>'):
            r = self.post("/crm/people/new", first_name="Cy", website=bad, tags="one")
            self.assertEqual(r.status_code, 400)
            self.assertIn('value="one"', r.get_data(as_text=True))

    def test_same_company(self):
        a, b = self.add("Ann Oak", organisation="Oak Co"), self.add("Bob Oak", organisation="oak co")
        firm = self.add("Oak Co", is_company=True)
        self.assertIn("Bob Oak", self.page(a))
        self.assertIn("Ann Oak", self.page(firm))
        self.assertNotIn("Al Turner", self.page(b).split("Also at")[1].split("</div>")[0])


class Notes(Base):
    def test_add_pin_change_delete(self):
        self.post(f"/crm/people/{self.al['id']}/note", body="Wants walnut <b>")
        self.post(f"/crm/people/{self.al['id']}/note", body="Second")
        first = [n for n in K.notes(self.db, self.al["id"]) if "walnut" in n["body"]][0]
        self.assertIn("&lt;b&gt;", self.c.get(f"/crm/people/{self.al['id']}").get_data(as_text=True))
        self.post(f"/crm/notes/{first['id']}", body="Wants oak", pinned="on")
        self.assertEqual([n["body"] for n in K.notes(self.db, self.al["id"]) if n["pinned"]], ["Wants oak"])
        other = [n for n in K.notes(self.db, self.al["id"]) if n["body"] == "Second"][0]
        self.post(f"/crm/notes/{other['id']}", body="Second", pinned="on")
        self.assertEqual([n["body"] for n in K.notes(self.db, self.al["id"]) if n["pinned"]], ["Second"])
        self.assertEqual(self.post(f"/crm/notes/{first['id']}", body=" ").status_code, 400)
        self.post(f"/crm/notes/{first['id']}/delete")
        self.assertNotIn("Wants oak", self.page(self.al))
        self.assertEqual(self.c.get(f"/crm/notes/{first['id']}").status_code, 404)

    def test_assistant_adds_marked_as_its_own(self):
        self.tool("add_note", id=self.al["id"], note="Prefers mornings")
        self.assertIn("Note from Dante", self.page(self.al))
        self.assertTrue(self.tool("add_note", id="ct_nope", note="x")["isError"])

    def test_signed_out_sees_nothing(self):
        n = K.add_note(self.db, self.al["id"], "secret", ME)
        f = K.add_follow_up(self.db, self.cfg, self.al["id"], "x", self.day(), ME)
        c = self.browser()
        for u in (f"/crm/notes/{n['id']}", f"/crm/follow-ups/{f['id']}", "/crm/follow-ups", "/crm/duplicates",
                  *(f"/crm/people/{self.al['id']}/{x}" for x in ("activity", "call", "same", "follow-up"))):
            r = c.get(u)
            self.assertEqual((r.status_code, r.headers["Location"]), (302, "/crm/signin"), u)
        c.post(f"/crm/notes/{n['id']}/delete")
        self.assertTrue(K.note(self.db, n["id"]))


class FollowUps(Base):
    def test_add_do_undo_change_remove(self):
        self.post(f"/crm/people/{self.al['id']}/follow-up", what="Call about quote", when="today")
        self.post(f"/crm/people/{self.al['id']}/follow-up", what="Send bill", when="date", due=self.day(3))
        f, later = K.follow_ups(self.db)
        self.assertEqual((f["due"], later["due"]), (self.day(), self.day(3)))
        t = self.text("/crm/")
        self.assertIn("Call about quote", t)
        self.assertNotIn("Send bill", t)
        self.assertIn("1 later follow-up", t)
        r = self.post(f"/crm/follow-ups/{f['id']}/done?back=/crm/")
        self.assertEqual(r.headers["Location"], "/crm/")
        self.assertEqual(self.post(f"/crm/follow-ups/{f['id']}/undo?back=https://evil.example/").headers["Location"],
                         f"/crm/people/{self.al['id']}")
        self.assertEqual(len(K.follow_ups(self.db)), 2)
        self.post(f"/crm/follow-ups/{later['id']}", what="Send the bill", when="tomorrow")
        self.assertEqual(K.follow_up(self.db, later["id"])["due"], self.day(1))
        self.post(f"/crm/follow-ups/{later['id']}/remove")
        self.assertEqual(len(K.follow_ups(self.db)), 1)
        for bad in ({"what": "", "when": "today"}, {"what": "x", "when": "date", "due": ""}, {"what": "x", "when": "date", "due": "2999-01-01"}):
            self.assertEqual(self.post(f"/crm/people/{self.al['id']}/follow-up", **bad).status_code, 400)

    def test_reminder_once_in_the_morning(self):
        self.cfg.follow_up_reminder_hour = 24            # not yet
        for what, d in (("Call Al", 0), ("Overdue", -2), ("Later", 2)):
            K.add_follow_up(self.db, self.cfg, self.al["id"], what, self.day(d), ME)
        with mock.patch.object(auto_contacts, "_channels", return_value=(True, True)), \
                mock.patch.object(G, "_owner_phone", return_value=({"id": self.al["id"]}, "+15045550100")):
            self.assertEqual(K.remind(self.db, self.cfg), 0)
            self.cfg.follow_up_reminder_hour = 0
            self.cfg.follow_up_reminders = False
            self.assertEqual(K.remind(self.db, self.cfg), 0)
            self.cfg.follow_up_reminders = True
            with mock.patch.object(auto_contacts, "_channels", return_value=(False, False)):
                self.assertEqual(K.remind(self.db, self.cfg), 0)      # nobody to tell: not marked as told
            self.assertEqual(K.remind(self.db, self.cfg), 2)
            self.assertEqual(K.remind(self.db, self.cfg), 0)
            K.add_follow_up(self.db, self.cfg, self.al["id"], "Just typed", self.day(), ME)
            self.assertEqual(K.remind(self.db, self.cfg), 0)
        body = self.db.one("SELECT body FROM sms_outbox WHERE kind='admin_notice' ORDER BY id DESC")["body"]
        self.assertIn("Overdue (Al Turner); Call Al (Al Turner)", body)
        self.assertNotIn("Later", body)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM email_outbox WHERE kind='followups'")["n"], 1)

    def test_assistant(self):
        f = self.tool("add_follow_up", contact_id=self.al["id"], what="Call Al", due=self.day(1))["added"]
        self.assertEqual((f["addedBy"], f["done"]), ("you", False))
        self.assertEqual(len(self.tool("list_follow_ups", until=self.day())["followUps"]), 0)
        self.assertEqual(len(self.tool("list_follow_ups")["followUps"]), 1)
        self.assertTrue(self.tool("update_follow_up", follow_up_id=f["followUpId"], done=True)["followUp"]["done"])
        self.assertIn("Call Al", self.page(self.al))
        for bad in ({"follow_up_id": 999}, {"follow_up_id": "1"}):
            self.assertTrue(self.tool("update_follow_up", **bad)["isError"])

    def test_birthdays(self):
        d = K.today(self.cfg) + timedelta(days=2)
        C.update(self.db, self.al["id"], {"dates": [{"label": "birthday", "date": f"--{d:%m-%d}"}]}, ME)
        self.assertEqual([x["due"] for x in K.coming_dates(self.db, self.cfg)], [d.isoformat()])
        self.assertIn("Birthday", self.text("/crm/"))


class Activity(Base):
    def fill(self):
        self.event("e1", "sms.received", **{"from": "+15045550111", "body": "Is it ready?"})
        self.event("e2", "call.received", callId="call_1", direction="inbound", **{"from": "+15045550111"})
        self.event("e3", "call.completed", callId="call_1", direction="inbound", durationSeconds=125,
                   transcript=[{"role": "agent", "text": "Hello"}, {"role": "user", "text": "About walnut"}], **{"from": "+15045550111"})
        self.event("e4", "sms.received", **{"from": "+15045550199", "body": "Stranger"})
        with self.db.transaction() as c:
            G.queue_sms(c, dedup_key="t1", kind="dante", to="+15045550111", body="Friday", contact_id=self.al["id"])
        self.db.execute("UPDATE sms_outbox SET status='sent', sent_at=?", (int(time.time()),))

    def test_list_and_words_go_with_retention(self):
        self.fill()
        self.assertEqual(K.sync(self.db, self.cfg), 4)
        self.assertEqual(K.sync(self.db, self.cfg), 0)
        p = self.page(self.al)
        for t in ("Is it ready?", "Friday", "About walnut", "2 min"):
            self.assertIn(t, p)
        self.assertNotIn("Stranger", p)
        self.db.execute("DELETE FROM events")
        self.db.execute("DELETE FROM sms_outbox")
        K.sync(self.db, self.cfg)
        p = self.page(self.al)
        self.assertNotIn("Is it ready?", p)
        self.assertEqual(len(K.activity(self.db, self.cfg, self.al)), 3)

    def test_conversations_are_kept_for_years_and_the_rest_is_not(self):
        from agentline_bridge.delivery import DeliveryWorker
        self.fill()
        K.keep_call(self.db, {"call_id": "k1", "direction": "inbound", "from_number": "+15045550111", "transcript": []})
        now = int(time.time())
        self.event("tech", "call.question", question="x")
        self.db.execute("INSERT INTO sms_outbox(dedup_key, kind, to_number, body, status, next_attempt_at, created_at) VALUES "
                        "('sys','admin_notice','+15045550100','b','sent',0,?)", (now,))
        count = lambda t, w="1=1": self.db.one(f"SELECT COUNT(*) n FROM {t} WHERE {w}")["n"]
        said = "name IN ('sms.received','call.completed')"
        before = (count("events", said), count("sms_outbox", "kind='dante'"), count("crm_calls"))
        def age(days):
            for t, col in (("events", "received_at"), ("sms_outbox", "created_at"), ("crm_calls", "at")):
                self.db.execute(f"UPDATE {t} SET {col}=?", (now - days * 86400,))
            DeliveryWorker(self.cfg, self.db, None).cleanup()
        age(400)
        self.assertEqual((count("events", said), count("sms_outbox", "kind='dante'"), count("crm_calls")), before)
        self.assertEqual((count("events"), count("sms_outbox")), before[:2])
        age(1100)
        self.assertEqual((count("events"), count("sms_outbox"), count("crm_calls")), (0, 0, 0))

    def test_long_calls_are_kept_whole_and_owner_only_calls_stay_with_the_owner(self):
        turns = [{"role": "user", "text": f"Line {i} " + "x" * 200} for i in range(300)]
        K.keep_call(self.db, {"call_id": "long", "direction": "inbound", "from_number": "+15045550111", "duration_seconds": 1800, "transcript": turns})
        K.keep_call(self.db, {"call_id": "long", "direction": "inbound", "transcript": []})             # a retry
        K.keep_call(self.db, {"call_id": "test", "test": True})
        K.keep_call(self.db, {"call_id": "odd", "transcript": 5, "from_number": {}})
        K.sync(self.db, self.cfg)
        a = next(x for x in K.activity(self.db, self.cfg, self.al) if x["seconds"] == 1800)
        self.assertEqual((len(a["turns"]), a["turns"][-1]["text"][:8]), (300, "Line 299"))
        self.assertNotIn("Line 299", json.dumps(self.tool("get_activity", id=self.al["id"])))   # it wasn't given this call
        self.event("e_long", "call.completed", callId="long", direction="inbound", transcript=turns[:2], **{"from": "+15045550111"})
        K.sync(self.db, self.cfg)
        self.assertIn("Line 299", json.dumps(self.tool("get_activity", id=self.al["id"])))
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM crm_activity WHERE akey='call:long'")["n"], 1)

    def test_older_activity_is_a_page_away(self):
        now = int(time.time())
        for i in range(250):                                    # five in every second
            self.db.execute("INSERT INTO crm_notes(contact_id, body, pinned, created_at, created_by, updated_at) VALUES (?,?,?,?,?,?)",
                            (self.al["id"], f"note {i}", False, now - i // 5, ME, now))
        seen, before = [], None
        for _ in range(5):
            items, before = K.activity_page(self.db, self.cfg, self.al, before)
            seen += [x["text"] for x in items]
            if not before:
                break
        self.assertEqual((len(seen), len(set(seen))), (250, 250))
        p = self.page(self.al, "/activity")
        self.assertIn("Show older", p)
        self.assertIn("kept for 3 years", p)
        self.assertIn("Back to the newest", self.page(self.al, f"/activity?before={now - 30}"))

    def test_number_that_gets_a_name_later(self):
        self.fill()
        K.sync(self.db, self.cfg)
        new = self.add("Sue New", "+15045550199")
        self.assertIn("Stranger", self.page(new))

    def test_assistant_sees_words_only_of_active_contacts(self):
        self.fill()
        K.sync(self.db, self.cfg)
        self.assertIn("Is it ready?", json.dumps(self.tool("get_activity", id=self.al["id"])))
        G.set_status(self.db, self.cfg, self.al["id"], "drop", ME)
        got = json.dumps(self.tool("get_activity", id=self.al["id"]))
        self.assertNotIn("Is it ready?", got)
        self.assertNotIn("walnut", got)

    def test_result_of_a_call_we_made_arrives_later(self):
        oc = OC.place_call(self.db, self.cfg, contact_id=self.al["id"], purpose="ask about oak", owner=ME)
        K.sync(self.db, self.cfg)
        self.db.execute("UPDATE outgoing_calls SET status='done', result='no_answer' WHERE id=?", (oc["outgoingCallId"],))
        K.sync(self.db, self.cfg, int(time.time()) - 3600)
        p = self.page(self.al)
        self.assertIn("no answer", p)
        self.assertIn("ask about oak", p)

    def test_appointment(self):
        self.db.execute("INSERT INTO audit_log(at, actor, action, detail) VALUES (?,?,?,?)", (
            int(time.time()), "dante", "scheduling.booked",
            json.dumps({"contact_id": self.al["id"], "start": "2027-01-04T15:00:00+00:00", "title": "Site visit"})))
        K.sync(self.db, self.cfg)
        self.assertIn("Site visit, Mon, Jan 4", self.page(self.al))


class Call(Base):
    def test_tap_places_it_without_asking_again(self):
        C.update(self.db, self.al["id"], {"may_call": False}, ME)
        before = self.db.one("SELECT COUNT(*) n FROM sms_outbox")["n"]
        r = self.post(f"/crm/people/{self.al['id']}/call", purpose="Confirm Friday", brief="9 or 11")
        self.assertEqual(r.status_code, 302)
        row = dict(self.db.one("SELECT * FROM outgoing_calls"))
        self.assertEqual((row["status"], row["decided_by"]), ("in_call", ME))
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM sms_outbox")["n"], before)
        self.assertFalse(self.get(self.al)["may_call"])           # this once; the switch stays
        r = self.post(f"/crm/people/{self.al['id']}/call", purpose="Again")
        self.assertIn("already waiting or in progress", r.get_data(as_text=True))

    def test_refusals(self):
        self.assertIn("Say what the call is about", self.post(f"/crm/people/{self.al['id']}/call").get_data(as_text=True))
        for status in ("opt_out", "drop", "pending"):
            c = self.add("X " + status, status=status, phone={"opt_out": "+15045550121", "drop": "+15045550122", "pending": "+15045550123"}[status])
            self.post(f"/crm/people/{c['id']}/call", purpose="Hi")
            self.assertNotIn("/call\"", self.page(c))
        with self.assertRaises(OC.CallRefused):
            OC.place_call(self.db, self.cfg, to="+15045550121", purpose="Hi", owner=ME)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM outgoing_calls")["n"], 0)

    def test_the_assistant_cannot_pass_as_the_owner(self):
        C.update(self.db, self.al["id"], {"may_call": False}, ME)
        r = self.tool("place_call", contact_id=self.al["id"], purpose="Hi", owner=ME)
        self.assertEqual(r["status"], "held")

    def test_settings_are_in_the_crm(self):
        save = lambda name, value, **kw: self.post("/crm/settings", name=name, value=value, **kw)
        for name, value, want in (("crm_google_voice", "business", "business"), ("follow_up_reminder_hour", "7", 7),
                                  ("crm_idle_h", "168", 168), ("conversation_keep_days", "1825", 1825), ("follow_up_reminders", "false", False)):
            self.assertEqual(save(name, value).status_code, 302)
            self.assertEqual(getattr(self.cfg, name), want)
        page = self.text("/crm/settings")
        self.assertRegex(page, r'value="business" data-auto checked')
        self.assertRegex(page, r'value="168" selected')
        self.assertNotIn("Send the reminder at", page)
        for name, value in (("crm_google_voice", "nonsense"), ("follow_up_reminder_hour", "24"), ("crm_idle_h", "0"),
                            ("crm_enabled", "false"), ("auto_contacts", "true"), ("nope", "1")):
            self.assertEqual(save(name, value).status_code, 400, name)
        self.assertTrue(self.cfg.crm_enabled)
        self.browser().post("/crm/settings", data={"name": "crm_google_voice", "value": "off"})   # not signed in
        self.assertEqual(self.cfg.crm_google_voice, "business")
        placed = {n for _, secs in S.LAYOUT for _, names in secs for n in names}
        self.assertFalse(placed & S.IN_CRM)
        self.assertIn("crm_enabled", placed)

    def test_a_tap_on_a_follow_up_opens_the_person(self):
        f = K.add_follow_up(self.db, self.cfg, self.al["id"], "Ring", self.day(), ME)
        change, person = f'href="/crm/follow-ups/{f["id"]}"', f'href="/crm/people/{self.al["id"]}"'
        for url in ("/crm/", "/crm/follow-ups"):
            html = self.text(url)
            self.assertNotIn(change, html, url)
            self.assertIn('<a class="grow" ' + person, html, url)
        self.assertIn(change, self.page(self.al))

    def test_google_voice(self):
        pal = self.add("Pat Pal", "+15045550131", kind="personal")
        gv = "https://voice.google.com/u/0/"
        self.assertNotIn(gv, self.page(self.al))
        self.cfg.crm_google_voice = "business"
        p = self.page(self.al)
        self.assertIn(gv + "calls?a=nc,%2B15045550111", p)
        self.assertIn('data-copy="+15045550111"', p)
        self.assertNotIn("sms:", p)
        self.assertNotIn("tel:", p)
        self.c.environ_base["HTTP_USER_AGENT"] = "Mozilla/5.0 (Linux; Android 16) Chrome/143"
        p = self.page(self.al)
        self.assertEqual(p.count('href="intent:+15045550111#Intent;scheme=tel;action=android.intent.action.DIAL;package=com.google.android.apps.'
                                 'googlevoice;S.browser_fallback_url=https%3A%2F%2Fvoice.google.com%2Fu%2F0%2Fcalls%3Fa%3Dnc%2C%252B15045550111;end"'), 2)
        self.assertNotIn(gv + "messages", p)
        self.assertIn('data-copy="+15045550111"', p)
        self.assertNotIn("tel:", p)
        self.assertNotIn("data-copy", self.page(pal))
        self.assertIn("sms:+15045550131", self.page(pal))
        self.assertIn("tel:+15045550131", self.page(pal))
        self.cfg.crm_google_voice = "everyone"
        self.assertNotIn("tel:", self.page(pal))


class Merge(Base):
    def same(self, a, b):
        return self.post(f"/crm/people/{a['id']}/same?other={b['id']}")

    def test_everything_comes_along(self):
        b = self.add("AL TURNER", "+15045550141", emails=["al@example.com"], stage="lead", tags=["Oak"], user_notes="Tall", may_call=True)
        C.update(self.db, self.al["id"], {"user_notes": "Kind"}, ME)
        K.add_note(self.db, b["id"], "From the double", ME)
        K.add_follow_up(self.db, self.cfg, b["id"], "Ring", self.day(), ME)
        self.assertIn("1 possible double", self.text("/crm/"))
        self.same(self.al, b)
        al = self.get(self.al)
        self.assertEqual([p["value"] for p in al["phones"]], ["+15045550111", "+15045550141"])
        self.assertEqual((al["stage"], al["tags"], al["user_notes"], al["may_call"]), ("lead", ["Oak"], "Kind\n\nTall", True))
        p = self.page(b)                                          # the old page leads to the one that is left
        self.assertIn("From the double", p)
        self.assertIn("Ring", p)
        self.assertEqual(G.contact_for_number(self.db, self.cfg, "+15045550141")["id"], al["id"])
        with self.assertRaises(C.ContactError):                   # can't come back while the numbers are here
            C.set_archived(self.db, b["id"], False, ME)

    def test_the_stricter_choice_stays(self):
        for i, status in enumerate(("opt_out", "drop", "reject")):
            for flip in (False, True):
                a = self.add(f"P{i}{flip}", f"+1504555020{i * 2 + flip}", may_call=True)
                b = self.add(f"Q{i}{flip}", f"+1504555030{i * 2 + flip}", status=status)
                a, b = (b, a) if flip else (a, b)
                self.same(a, b)
                self.assertEqual(self.get(a)["status"], status, (status, flip))
        quiet = self.add("Quiet", "+15045550151", may_text=False)
        self.same(self.al, quiet)
        self.assertEqual((self.get(self.al)["may_text"], self.get(self.al)["may_call"]), (False, False))

    def test_new_number_of_someone_known(self):
        new = C.create(self.db, {"name": "+1 504-555-0161", "phones": ["+15045550161"], "status": "pending", "trust_level": "unknown"}, "system")
        G._hold(self.db, new, "in", {"name": "sms.received", "eid": "x", "occurred": "2026-12-28T20:00:00Z", "data": {"body": "It's Al"}})
        G.request_approval(self.db, self.cfg, new, "inbound", True)
        self.same(new, self.al)                                   # opened from the unknown number's page
        got = self.get(new)
        self.assertEqual((got["name"], got["status"], got["may_call"], got["trust_level"]), ("Al Turner", "active", True, "normal"))
        self.assertIsNone(self.db.one("SELECT id FROM approval_requests WHERE resolved_at IS NULL"))
        self.assertTrue(self.get(self.al)["archived_at"])

    def test_refused_changes_nothing(self):
        C.update(self.db, self.al["id"], {"phones": [f"+1504555017{i}" for i in range(4)]}, ME)
        b = self.add("Al Turner", "+15045550181")
        self.same(self.al, b)
        self.assertIsNone(self.get(b)["archived_at"])
        self.assertEqual(len(self.get(self.al)["phones"]), 4)
        C.set_owner(self.db, b["id"], ME)
        self.same(self.add("Someone", "+15045550182"), b)
        self.assertIsNone(self.get(b)["archived_at"])

    def test_not_the_same(self):
        b = self.add("Al Turner", "+15045550191")
        self.assertEqual(len(K.possible_duplicates(self.db)), 1)
        self.post(f"/crm/people/{b['id']}/not-same?other={self.al['id']}")
        self.assertEqual(K.possible_duplicates(self.db), [])
