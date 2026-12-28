"""ALWAYS (John, 2026-12-28, v0.31.0): approve a held call and let the assistant call that contact from then on."""
from agentline_bridge import contacts as C, outgoing_calls as OC
import tests.test_gatekeeper as TG
from tests.test_outgoing_calls import ANN, NEW, CallBase


class Always(CallBase):
    def held(self, **kw):
        res = self.place(**kw)["structuredContent"]
        self.assertEqual(res["status"], "held", res)
        return OC.get(self.db, res["outgoingCallId"])

    def set(self, **kw):
        for k, v in kw.items():
            self.db.execute(f"UPDATE contacts SET {k}=? WHERE id=?", (v, self.ann["id"]))

    def notice(self):
        return " ".join(r["body"] for r in self.outbox("admin_notice"))

    def always(self, row):
        self.assertEqual(self.text_in(TG.OWNER, f"Always {row['code']}"), "admin_command")
        return " ".join(r["body"] for r in self.outbox("admin_reply"))

    def test_turns_on_calls_and_trust(self):
        self.set(may_call=False, trust_level="unknown")
        row = self.held()
        self.assertIn(f"ALWAYS {row['code']}", self.notice())
        self.assertIn("may call and text Ann Lee without asking", self.always(row))
        c = C.get(self.db, self.ann["id"])
        self.assertEqual((c["may_call"], c["trust_level"], c["may_share_private"]), (True, "normal", False))
        self.assertEqual(len(self.dial.posts), 1)
        self.db.execute("UPDATE outgoing_calls SET status='done'")
        self.assertEqual(self.place()["structuredContent"]["status"], "dialling")  # no approval any more

    def test_approved_still_changes_nothing(self):
        self.set(may_call=False, trust_level="unknown")
        self.text_in(TG.OWNER, f"APPROVED {self.held()['code']}")
        c = C.get(self.db, self.ann["id"])
        self.assertEqual((c["may_call"], c["trust_level"]), (False, "unknown"))

    def test_turns_on_texts_with_calls(self):
        self.set(may_call=False, may_text=False)
        self.always(self.held())
        c = C.get(self.db, self.ann["id"])
        self.assertEqual((c["may_call"], c["may_text"]), (True, True))

    def test_texts_left_off_when_calls_were_already_on(self):
        self.set(may_text=False, trust_level="unknown")
        self.assertIn("may call Ann Lee without", self.always(self.held()))
        self.assertFalse(C.get(self.db, self.ann["id"])["may_text"])

    def test_high_trust_kept(self):
        self.set(may_call=False, trust_level="high")
        self.always(self.held())
        c = C.get(self.db, self.ann["id"])
        self.assertEqual((c["may_call"], c["trust_level"]), (True, "high"))

    def test_pending_becomes_active(self):
        self.set(status="pending", may_call=False, trust_level="unknown")
        self.always(self.held())
        c = C.get(self.db, self.ann["id"])
        self.assertEqual((c["status"], c["may_call"], c["trust_level"]), ("active", True, "normal"))

    def test_new_number(self):
        row = self.held(contact_id=None, to=NEW, name="Pat Doe")
        self.assertIn("may call and text Pat Doe without asking", self.always(row))
        c = self.contact(NEW)
        self.assertEqual((c["status"], c["may_call"], c["trust_level"]), ("active", True, "normal"))

    def test_not_offered_when_already_allowed(self):
        self.set(trust_level="normal")
        self.cfg.call_out_per_day = 0
        row = self.held()
        self.assertIn(f"APPROVED {row['code']}", self.notice())
        self.assertNotIn("ALWAYS", self.notice())

    def test_blocked_while_waiting_grants_nothing(self):
        self.set(may_call=False, may_text=False)
        row = self.held()
        self.set(status="opt_out")
        self.always(row)
        c = C.get(self.db, self.ann["id"])
        self.assertEqual((c["status"], c["may_call"], c["may_text"]), ("opt_out", False, False))
        self.assertEqual(self.dial.posts, [])

    def test_only_from_the_owner(self):
        self.set(may_call=False)
        row = self.held()
        self.text_in(ANN, f"ALWAYS {row['code']}")
        self.assertEqual(OC.get(self.db, row["id"])["status"], "held")
        self.assertFalse(C.get(self.db, self.ann["id"])["may_call"])

    def test_person_request_unchanged(self):
        self.text_in(TG.STRANGER, "Hi there")
        code = self.code_for(TG.STRANGER)
        self.text_in(TG.OWNER, f"ALWAYS {code}")
        self.assertIn("only for calls", self.outbox("admin_reply")[-1]["body"])
        self.assertEqual(self.contact(TG.STRANGER)["status"], "pending")

    def test_quick_question_not_saved(self):
        self.cfg.quick_call_needs_approval = True
        row = self.held(contact_id=None, to=NEW, purpose=None, brief=None, question="what time you close today")
        self.assertNotIn("ALWAYS", self.notice())
        self.assertIn("isn't a contact", self.always(row))
        self.assertIsNone(self.contact(NEW))
        self.assertEqual(len(self.dial.posts), 1)


class AlwaysPanel(TG.Panel):
    def test_button(self):
        from unittest import mock
        from agentline_bridge import billing
        from tests.test_outgoing_calls import FakeDial
        self.cfg.outgoing_calls_enabled = True
        ann = C.create(self.db, {"name": "Ann Lee", "phones": [ANN]}, "admin:john")
        with mock.patch.object(OC, "agentline_post", FakeDial()), \
                mock.patch.object(billing, "account", lambda cfg, refresh=False: {"ok": True, "data": {"balance": 20.0}}):
            res = OC.place_call(self.db, self.cfg, contact_id=ann["id"], purpose="Dinner")
            self.assertIn("Always allow and call", self.c.get("/admin/approvals").get_data(as_text=True))
            r = self.c.post(f"/admin/approvals/calls/{res['outgoingCallId']}/always",
                            data={"csrf_token": self.tok("/admin/approvals")}, follow_redirects=True)
        self.assertIn("without asking", r.get_data(as_text=True))
        self.assertTrue(C.get(self.db, ann["id"])["may_call"])
