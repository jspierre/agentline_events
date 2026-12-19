"""Quick-question calls (v0.27.0): place_call with `question` gives no names, doesn't add contacts, one try."""
import json as _json
import time
from unittest import mock

from agentline_bridge import agentline, billing, call_questions as Q, call_scripts as CS, contacts as C
from agentline_bridge import outgoing_calls as OC, outgoing_scripts as OS, settings as S
import tests.test_gatekeeper as TG
from tests.test_outgoing_calls import ANN, CallBase, FakeDial

SHOP = "+15045550155"


class Words(TG.Base):
    def test_tidy_question(self):
        for raw, want in (("What time do you close today?", "what time do you close today"),
                          ("I was wondering what time you close today", "what time you close today"),
                          ("Hi there, I was wondering, are you open Sunday?", "are you open Sunday"),
                          ("if you have the iPhone 16 in stock.", "if you have the iPhone 16 in stock"),
                          ("IKEA hours?", "IKEA hours")):
            self.assertEqual(OS.tidy_question(raw), want)

    def test_opening_words_and_setting(self):
        self.assertEqual(OS.question_words(self.cfg, "What time you close today?"),
                         "Hi there. I was wondering what time you close today?")
        s = S.BY_NAME["call_intro_question"]
        self.assertEqual(S.parse(s, "Hello! Could you tell me {question}?"), "Hello! Could you tell me {question}?")
        for bad in ("Hi, it's {voice}. {question}?", "Hello there."):
            with self.assertRaises(S.SettingError):
                S.parse(s, bad)
        self.assertEqual((self.cfg.quick_call_max_minutes, self.cfg.quick_call_needs_approval), (3, False))

    def test_template_has_no_names(self):
        self.assertEqual(OS.check(OS.DEFAULT_QUESTION_PROMPT, "question"), OS.DEFAULT_QUESTION_PROMPT)
        with self.assertRaises(OS.ScriptError) as e:
            OS.check("Ask {question} for {owner}", "question")
        self.assertIn("give no names", str(e.exception))
        with self.assertRaises(OS.ScriptError):
            OS.check("No question here", "question")
        text = OS.render_question(self.cfg, OS.current(self.db, "question"), "what time you close", "")
        for name in (self.cfg.owner_name, self.cfg.voice_name, self.cfg.assistant_name):
            self.assertNotIn(name, text)
        self.assertIn("Finish within 3 minutes", text)
        self.assertIn("(none)", text)
        self.assertEqual(OS.current(self.db)["version"], 1)  # the two templates are separate


class QuickCall(CallBase):
    def ask(self, **kw):
        args = {"to": SHOP, "question": "what time you close today"}
        args.update(kw)
        return self.tool("place_call", **{k: v for k, v in args.items() if v is not None})

    def test_new_number_called_at_once_without_names_or_contact(self):
        contacts_before = self.db.one("SELECT COUNT(*) c FROM contacts")["c"]
        r = self.ask(brief="The store on Main Street.")
        self.assertFalse(r["isError"], r)
        res = r["structuredContent"]
        self.assertEqual((res["status"], res["kind"], res["contactId"]), ("dialling", "question", None))
        path, payload = self.dial.posts[0]
        self.assertEqual((path, payload["to_number"]), ("/v1/calls", SHOP))
        self.assertEqual(payload["initial_greeting"], "Hi there. I was wondering what time you close today?")
        for name in ("John", "Damon", "Dante"):
            self.assertNotIn(name, payload["system_prompt"])
            self.assertNotIn(name, payload["initial_greeting"])
        self.assertIn("The store on Main Street.", payload["system_prompt"])
        self.assertEqual(self.db.one("SELECT COUNT(*) c FROM contacts")["c"], contacts_before)
        row = OC.get(self.db, res["outgoingCallId"])
        self.assertEqual((row["kind"], row["contact_id"], row["purpose"]), ("question", None, "what time you close today"))
        t = self.db.one("SELECT cost_cents FROM outgoing_call_tries")
        self.assertEqual(t["cost_cents"], 36)  # 3 minutes at $0.12, not the 10-minute estimate
        self.assertEqual(self.outbox("admin_notice"), [])

    def test_existing_contact_by_id_still_anonymous(self):
        r = self.ask(to=None, contact_id=self.ann["id"])
        payload = self.dial.posts[0][1]
        self.assertEqual(payload["to_number"], ANN)
        self.assertNotIn("Ann", payload["initial_greeting"])
        self.assertEqual(r["structuredContent"]["contactId"], self.ann["id"])

    def test_refusals(self):
        for kw, code in (({"question": "  ?"}, "invalid"),
                         ({"question": "if John St. Pierre's order is ready"}, "names_not_allowed")):
            self.cfg.owner_full_name = "John St. Pierre"
            self.assertEqual(self.ask(**kw)["structuredContent"]["error"], code, kw)
        self.cfg.private_hold = ["123 Elm Street | home address"]
        r = self.ask(brief="Deliver to 123 Elm Street.")
        self.assertEqual(r["structuredContent"]["error"], "private_detail")
        self.db.execute("UPDATE contacts SET status='opt_out' WHERE id=?", (self.ann["id"],))
        self.assertEqual(self.ask(to=ANN)["structuredContent"]["error"], "opted_out")
        self.assertEqual(self.dial.posts, [])

    def test_approval_setting_holds_and_approval_adds_no_contact(self):
        self.cfg.quick_call_needs_approval = True
        res = self.ask()["structuredContent"]
        self.assertEqual(res["status"], "held")
        self.assertEqual(res["holdReasons"], ["the number isn't one of your contacts"])
        row = OC.approve(self.db, self.cfg, res["outgoingCallId"], "admin:john")
        self.assertEqual((row["status"], row["contact_id"]), ("in_call", None))
        self.assertFalse(C.find_by_phone(self.db, SHOP, "1"))
        self.assertEqual(self.dial.posts[0][1]["initial_greeting"],
                         "Hi there. I was wondering what time you close today?")

    def test_limits_and_hours_still_apply(self):
        self.cfg.call_out_per_day = 0
        res = self.ask()["structuredContent"]
        self.assertEqual(res["status"], "held")
        self.assertIn("daily call limit", " ".join(res["holdReasons"]))

    def test_tool_schema(self):
        tool = next(t for t in self.mcp.tools() if t["name"] == "place_call")
        self.assertIn("question", tool["inputSchema"]["properties"])
        self.assertNotIn("required", tool["inputSchema"])
        self.assertIn("I was wondering", tool["description"])
        self.assertNotIn("Call4Me", tool["description"])
        self.assertEqual(self.tool("place_call", to=SHOP)["structuredContent"]["error"], "invalid")


class QuickResults(QuickCall):
    def setUp(self):
        super().setUp()
        self.facts = []
        p = mock.patch.object(CS, "agentline_call", lambda cfg, m, path, payload=None, params=None:
                              self.facts.append((m, payload or params)))
        p.start()
        self.addCleanup(p.stop)
        self.n = 0

    def end(self, call_id, status="completed", etype="call.completed", transcript=None):
        self.n += 1
        env = {"call_id": call_id, "status": status, "direction": "outbound", "from_number": "+12105550000",
               "to_number": SHOP, "duration_seconds": 50, "transcript": transcript or [],
               "event_id": f"evt_q{self.n}", "agent_id": "agt_test", "event_type": etype}
        raw = _json.dumps(env).encode()
        agentline.handle_webhook(self.db, self.cfg, {"X-Webhook-Signature": TG.sign(raw)}, raw, "127.0.0.1")
        return self.db.one("SELECT outcome FROM webhook_receipts WHERE provider_event_id=?", (env["event_id"],))["outcome"]

    def test_no_retry_when_switched_off(self):
        self.cfg.quick_call_retry_1_min = 0
        res = self.ask()["structuredContent"]
        self.assertEqual(self.end(res["callId"], status="no-answer", etype="call.no-answer"), "outgoing_no_answer")
        row = OC.get(self.db, res["outgoingCallId"])
        self.assertEqual((row["status"], row["tries"]), ("done", 1))

    def test_answered_result_email_and_events(self):
        self.cfg.call_out_routing = "both"
        res = self.ask()["structuredContent"]
        talk = [{"role": "agent", "text": "Hi there. I was wondering what time you close today?"},
                {"role": "human", "text": "We close at nine."}]
        self.assertEqual(self.end(res["callId"], transcript=talk), "outgoing_answered")
        evs = [e for e in self.events() if e.get("outgoingCallId") == res["outgoingCallId"]]
        self.assertTrue(evs and all(e.get("kind") == "question" for e in evs))
        mail = self.db.one("SELECT subject, body FROM email_outbox WHERE kind='call.outgoing'")
        self.assertIn("with a quick question (no names given)", mail["body"])
        self.assertIn("Question: I was wondering what time you close today?", mail["body"])

    def test_return_note_and_longest_call(self):
        res = self.ask()["structuredContent"]
        m, payload = self.facts[-1]
        self.assertIn("with a quick question", payload["value"])
        self.db.execute("UPDATE outgoing_call_tries SET started_at=?", (int(time.time()) - 4 * 60,))
        OC.enforce_longest(self.db, self.cfg)  # past 3 minutes: hang up (a normal call would have 10)
        self.assertEqual(self.dial.posts[-1][0], f"/v1/calls/{res['callId']}/hangup")


class QuickQuestionsMidCall(QuickCall):
    def setUp(self):
        super().setUp()
        self.pushes = []
        for target, attr, fake in ((Q, "push_context", lambda cfg, c, t, d, ctx: self.pushes.append((d, ctx)) or 200),
                                   (CS, "agentline_call", lambda *a, **k: None),
                                   (Q, "_async", lambda fn, *a: fn(*a))):
            p = mock.patch.object(target, attr, fake)
            p.start()
            self.addCleanup(p.stop)
        self.cfg.call_question_mode = "assistant"

    def test_business_question_goes_to_the_assistant(self):
        res = self.ask()["structuredContent"]
        with mock.patch.object(Q, "_subscribed", lambda db, cfg: True):
            env = {"call_id": res["callId"], "turn_id": "turn_qq1xxxxx", "task_id": "turn_qq1xxxxx", "revision": 1,
                   "ask": "Which location, Main Street or the mall?", "transcript": [], "expires_in_s": 180,
                   "event_id": "evt_qq1", "agent_id": "agt_test", "event_type": "call.utterance"}
            raw = _json.dumps(env).encode()
            agentline.handle_webhook(self.db, self.cfg, {"X-Webhook-Signature": TG.sign(raw)}, raw, "127.0.0.1")
        q = self.db.one("SELECT * FROM call_questions")
        self.assertEqual((q["from_number"], q["contact_id"], q["mode"]), (SHOP, None, "assistant"))
        ev = [e for e in self.events() if e.get("turnId") == "turn_qq1xxxxx"][0]
        self.assertEqual(ev["outgoingCall"]["kind"], "question")
        self.assertIn("no names", ev["outgoingCall"]["note"])


class QuickPanel(TG.Panel):
    test_approvals_page_and_buttons = test_status_change_in_edit_form_resolves = None

    def test_question_script_page_publish_restore(self):
        page = self.c.get("/admin/calls/question-script").get_data(as_text=True)
        self.assertIn("Quick questions", page)
        self.assertIn("Hi there. I was wondering what time you close today?", page)
        tok = self.tok("/admin/calls/question-script")
        r = self.c.post("/admin/calls/question-script", data={"csrf_token": tok, "note": "",
                                                               "system_prompt": "Ask {question} for {owner}"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("give no names", r.get_data(as_text=True))
        r = self.c.post("/admin/calls/question-script", data={"csrf_token": tok, "note": "short",
                                                               "system_prompt": "Ask: {question}"})
        self.assertEqual(r.status_code, 302)
        cur = OS.current(self.db, "question")
        self.assertEqual((cur["version"], cur["system_prompt"]), (2, "Ask: {question}"))
        self.assertIn("+ Ask: {question}", self.c.get(f"/admin/calls/question-script/{cur['id']}").get_data(as_text=True))
        v1 = OS.versions(self.db, "question")[-1]["id"]
        self.c.post(f"/admin/calls/question-script/{v1}/restore", data={"csrf_token": tok})
        self.assertEqual(OS.current(self.db, "question")["system_prompt"], OS.DEFAULT_QUESTION_PROMPT)
        self.assertEqual(OS.current(self.db)["version"], 1)  # the people template is untouched
        self.assertEqual(len(self.db.query("SELECT id FROM audit_log WHERE action='question_script.publish'")), 2)

    def test_settings_calls_and_approvals_pages(self):
        page = self.c.get("/admin/settings").get_data(as_text=True)
        for text in ("Quick-question calls", "Longest quick-question call", "Opening words: quick question"):
            self.assertIn(text, page)
        self.cfg.outgoing_calls_enabled = True
        self.cfg.quick_call_needs_approval = True
        for target, attr, fake in ((OC, "agentline_post", FakeDial()),
                                   (billing, "account", lambda cfg, refresh=False: {"ok": False})):
            p = mock.patch.object(target, attr, fake)
            p.start()
            self.addCleanup(p.stop)
        OC.place_call(self.db, self.cfg, to=SHOP, question="if you sell propane")
        appr = self.c.get("/admin/approvals").get_data(as_text=True)
        self.assertIn("Quick question, no names", appr)
        self.assertIn("I was wondering if you sell propane?", appr)
        calls = self.c.get("/admin/calls").get_data(as_text=True)
        self.assertIn("Quick question", calls)
        self.assertIn("Not a contact", calls)


class QuickFollowUp(QuickResults):
    """v0.27.1: John's first live quick call ended unanswered and Dante never heard back."""

    def subscribe(self, name):
        now = int(time.time())
        self.db.execute("INSERT INTO subscriptions(id, principal, name, arguments_json, url, secret, created_at, "
                        "refreshed_at, expires_at, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        ("sub_" + name, "owner", name, _json.dumps({"agentId": self.cfg.agentline_agent_id}),
                         "https://example.com/cb", "whsec_x", now, now, now + 3600, "active"))

    def test_call_outgoing_events_reach_the_subscription(self):
        self.subscribe("call.outgoing")
        res = self.ask()["structuredContent"]
        self.end(res["callId"], status="no-answer", etype="call.no-answer")
        bodies = [_json.loads(r["body"]) for r in self.db.query(
            "SELECT body FROM deliveries WHERE subscription_id='sub_call.outgoing' ORDER BY id")]
        stages = [b["data"]["stage"] for b in bodies]
        self.assertIn("retry_scheduled", stages)  # v0.27.2: quick questions try again
        self.assertTrue(all(b["data"]["agentId"] == self.cfg.agentline_agent_id for b in bodies))

    def test_check_call(self):
        res = self.ask()["structuredContent"]
        r = self.tool("check_call", outgoingCallId=res["outgoingCallId"])["structuredContent"]
        self.assertEqual((r["stage"], r["kind"], r["callId"]), ("in_progress", "question", res["callId"]))
        self.end(res["callId"], status="no-answer", etype="call.no-answer")
        r = self.tool("check_call", outgoingCallId=res["outgoingCallId"])["structuredContent"]
        self.assertEqual((r["stage"], r["result"]), ("retry_scheduled", "no_answer"))
        self.assertEqual(self.tool("check_call")["structuredContent"]["calls"][0]["outgoingCallId"],
                         res["outgoingCallId"])
        self.assertTrue(self.tool("check_call", outgoingCallId=99999)["isError"])

    def test_get_call_allows_the_quick_call_but_not_strangers(self):
        from agentline_bridge import history as H
        res = self.ask()["structuredContent"]
        calls = {res["callId"]: {"id": res["callId"], "agent_id": self.cfg.agentline_agent_id,
                                 "direction": "outbound", "to_number": SHOP, "status": "completed",
                                 "transcript": [{"role": "human", "text": "We close at nine."}]},
                 "call_other": {"id": "call_other", "agent_id": self.cfg.agentline_agent_id,
                                "direction": "inbound", "from_number": "+15045550999", "status": "completed",
                                "transcript": []}}
        with mock.patch.object(H, "agentline_get", lambda cfg, path, params=None: calls[path.rsplit("/", 1)[1]]):
            ok = self.tool("get_call", call_id=res["callId"])
            self.assertFalse(ok["isError"], ok)
            self.assertEqual(ok["structuredContent"]["transcript"][0]["text"], "We close at nine.")
            self.assertTrue(self.tool("get_call", call_id="call_other")["isError"])


class QuickRetries(QuickResults):
    """v0.27.2: no answer on a quick question -> tries again after 15, 30 and 60 minutes, then fails (John)."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(OC, "in_calling_hours", lambda cfg, contact=None, now=None: True)
        p.start()
        self.addCleanup(p.stop)

    def latest(self, oc):
        return self.db.one("SELECT call_id FROM outgoing_call_tries WHERE outgoing_call_id=? ORDER BY try_no DESC",
                           (oc,))["call_id"]

    def due(self, oc):
        self.db.execute("UPDATE outgoing_calls SET next_try_at=? WHERE id=?", (int(time.time()) - 1, oc))
        self.assertEqual(OC.run_retries(self.db, self.cfg), 1)

    def test_schedule_15_30_60_then_fails(self):
        self.assertEqual((self.cfg.quick_call_retry_1_min, self.cfg.quick_call_retry_2_min,
                          self.cfg.quick_call_retry_3_min), (15, 30, 60))
        before = self.db.one("SELECT COUNT(*) c FROM contacts")["c"]
        res = self.ask()["structuredContent"]
        oc = res["outgoingCallId"]
        for n, gap in ((1, 15), (2, 30), (3, 60)):
            etype, status = (("call.completed", "completed") if n == 2 else ("call.no-answer", "no-answer"))
            if n == 2:  # a recording picked up: no message on a quick question, so it counts as no answer
                with mock.patch.object(OC, "classify", lambda e, s: ("voicemail", "voicemail")):
                    self.assertEqual(self.end(self.latest(oc), status=status, etype=etype), "outgoing_retry")
            else:
                self.assertEqual(self.end(self.latest(oc), status=status, etype=etype), "outgoing_retry")
            row = OC.get(self.db, oc)
            self.assertEqual((row["status"], row["tries"]), ("retry_wait", n))
            self.assertAlmostEqual(row["next_try_at"], time.time() + gap * 60, delta=5)
            self.assertEqual(OC.run_retries(self.db, self.cfg), 0)  # not due yet
            self.due(oc)
            self.assertEqual(OC.get(self.db, oc)["tries"], n + 1)
        self.assertEqual(self.end(self.latest(oc), status="no-answer", etype="call.no-answer"), "outgoing_no_answer")
        row = OC.get(self.db, oc)
        self.assertEqual((row["status"], row["result"], row["tries"]), ("done", "no_answer", 4))
        dials = [p for p in self.dial.posts if p[0] == "/v1/calls"]
        self.assertEqual(len(dials), 4)
        for _, payload in dials:  # every try is still anonymous, to the same number
            self.assertEqual(payload["to_number"], SHOP)
            self.assertNotIn("John", payload["system_prompt"] + payload["initial_greeting"])
        self.assertEqual(self.db.one("SELECT COUNT(*) c FROM contacts")["c"], before)
        ev = [e for e in self.out_events() if e["outgoingCallId"] == oc]
        stages = sorted(e["stage"] for e in ev)
        self.assertEqual(stages.count("retry_scheduled"), 3)
        self.assertIn("no_answer", stages)
        details = " ".join(e["detail"] for e in ev)
        for n in (2, 3, 4):
            self.assertIn(f"Try {n} of 4", details)
        self.assertIn("after 4 tries", details)
        self.assertEqual(self.db.one("SELECT COUNT(*) c FROM email_outbox WHERE kind='call.outgoing'")["c"], 1)

    def test_two_retries_when_third_gap_is_zero(self):
        self.cfg.quick_call_retry_3_min = 0
        res = self.ask()["structuredContent"]
        oc = res["outgoingCallId"]
        for _ in range(2):
            self.assertEqual(self.end(self.latest(oc), status="no-answer", etype="call.no-answer"), "outgoing_retry")
            self.due(oc)
        self.assertEqual(self.end(self.latest(oc), status="no-answer", etype="call.no-answer"), "outgoing_no_answer")
        self.assertEqual(OC.get(self.db, oc)["tries"], 3)

    def test_no_second_call_while_waiting_and_cancel_stops_retries(self):
        res = self.ask()["structuredContent"]
        oc = res["outgoingCallId"]
        self.end(res["callId"], status="no-answer", etype="call.no-answer")
        again = self.ask()
        self.assertTrue(again["isError"])
        self.assertEqual(again["structuredContent"]["error"], "already_requested")
        r = self.tool("cancel_call", outgoingCallId=oc)["structuredContent"]
        self.assertEqual((r["status"], r["detail"]), ("cancelled", "No more tries."))
        self.db.execute("UPDATE outgoing_calls SET next_try_at=? WHERE id=?", (int(time.time()) - 1, oc))
        self.assertEqual(OC.run_retries(self.db, self.cfg), 0)
        self.assertEqual(self.tool("check_call", outgoingCallId=oc)["structuredContent"]["stage"], "cancelled")

    def test_settings_panel_has_the_schedule(self):
        for name in ("quick_call_retry_1_min", "quick_call_retry_2_min", "quick_call_retry_3_min"):
            s = S.BY_NAME[name]
            self.assertEqual(S.parse(s, "0"), 0)
            with self.assertRaises(S.SettingError):
                S.parse(s, "-5")
        self.assertIn("quick_call_retry_2_min", repr(S.LAYOUT))
