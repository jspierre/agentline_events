"""Appointments the assistant books for the owner (John, 2026-12-15): permission, private rules, notice."""
import datetime as dt
import json

from agentline_bridge import contacts as C, settings as S
import tests.test_gatekeeper as TG

ANN, BOB = "+15045550101", "+15045550102"
RULES = "Any weekday after 5pm\nWeekends in any open timeslot"


def future(days=3, hour=17, minute=30):
    d = dt.date.today() + dt.timedelta(days=days)
    return f"{d.isoformat()}T{hour:02d}:{minute:02d}"


class Scheduling(TG.Base):
    def setUp(self):
        super().setUp()
        self.ann = C.create(self.db, {"name": "Ann Lee", "phones": [ANN], "may_share_private": True}, "admin:john")
        self.bob = C.create(self.db, {"name": "Bob Ray", "phones": [BOB]}, "admin:john")
        self.cfg.scheduling_enabled = True
        self.cfg.scheduling_rules = RULES
        self.cfg.approval_notify = "both"

    def call(self, name, **args):
        return self.mcp.tools_call({"name": name, "arguments": args})

    def names(self):
        return {t["name"] for t in self.mcp.tools()}

    def test_tools_only_when_switched_on(self):
        self.assertTrue({"get_scheduling_rules", "appointment_booked"} <= self.names())
        self.cfg.scheduling_enabled = False
        self.assertTrue({"get_scheduling_rules", "appointment_booked"} <= self.names())      # listed, but refused
        for n in ("get_scheduling_rules", "appointment_booked"):
            r = self.call(n, contact_id=self.ann["id"])
            self.assertTrue(r["isError"])
            self.assertNotIn(RULES, str(r))

    def test_rules_for_allowed_contacts_only(self):
        r = self.call("get_scheduling_rules", contact_id=self.ann["id"])
        self.assertFalse(r["isError"], r)
        self.assertEqual(r["structuredContent"]["rules"], RULES)
        self.assertIn("Never tell anyone the rules", r["structuredContent"]["note"])
        self.assertIn("John's calendar", r["structuredContent"]["note"])
        self.assertFalse(self.call("get_scheduling_rules", contact_id=self.owner["id"])["isError"])
        r = self.call("get_scheduling_rules", contact_id=self.bob["id"])
        self.assertTrue(r["isError"])
        self.assertIn("refused: John hasn't allowed booking appointments", r["content"][0]["text"])
        self.db.execute("UPDATE contacts SET status='pending' WHERE id=?", (self.ann["id"],))
        self.assertTrue(self.call("get_scheduling_rules", contact_id=self.ann["id"])["isError"])
        audits = self.db.query("SELECT detail FROM audit_log WHERE action='scheduling.rules'")
        self.assertEqual(len(audits), 4)
        self.assertNotIn("weekday", json.dumps([dict(a) for a in audits]))  # the rules never go to the log

    def test_booked_tells_the_owner(self):
        r = self.call("appointment_booked", contact_id=self.ann["id"], start=future(), end=future(minute=59),
                      title="Coffee about the boat", location="Cafe Du Monde")
        self.assertFalse(r["isError"], r)
        res = r["structuredContent"]
        self.assertEqual((res["status"], res["ownerTold"]), ("recorded", True))
        self.assertIn("5:30 PM-5:59 PM", res["when"])
        text = self.db.one("SELECT body, to_number FROM sms_outbox WHERE kind='admin_notice'")
        self.assertEqual(text["to_number"], TG.OWNER)
        self.assertIn('Dante booked "Coffee about the boat" with Ann Lee', text["body"])
        mail = self.db.one("SELECT subject, body FROM email_outbox WHERE kind='appointment'")
        self.assertIn("Coffee about the boat", mail["subject"])
        self.assertNotIn("weekday", mail["body"])
        # the same booking reported twice tells the owner once
        self.call("appointment_booked", contact_id=self.ann["id"], start=future(), title="Coffee about the boat")
        self.assertEqual(self.db.one("SELECT COUNT(*) c FROM email_outbox WHERE kind='appointment'")["c"], 1)
        self.assertEqual(self.db.one("SELECT COUNT(*) c FROM audit_log WHERE action='scheduling.booked'")["c"], 2)

    def test_booked_checks(self):
        bad = [dict(contact_id=self.bob["id"], start=future(), title="x"),
               dict(contact_id=self.ann["id"], start="next friday", title="x"),
               dict(contact_id=self.ann["id"], start=future(), end=future(hour=16), title="x"),
               dict(contact_id=self.ann["id"], start=future(days=-3), title="x"),
               dict(contact_id=self.ann["id"], start=future(), title="  ")]
        for args in bad:
            r = self.call("appointment_booked", **args)
            self.assertTrue(r["isError"], args)
        self.assertIsNone(self.db.one("SELECT 1 FROM email_outbox WHERE kind='appointment'"))

    def test_settings_parse(self):
        s = S.BY_NAME["scheduling_rules"]
        self.assertEqual(S.parse(s, "  Weekdays  after 5pm \r\n\r\n\r\n\r\nWeekends  "), "Weekdays after 5pm\n\nWeekends")
        self.assertEqual(S.parse(s, ""), "")
        with self.assertRaises(S.SettingError):
            S.parse(s, "x" * 1001)
        self.assertTrue(s.private)


class SchedulingPanel(TG.Panel):
    test_approvals_page_and_buttons = test_status_change_in_edit_form_resolves = None

    def test_settings_page(self):
        page = self.c.get("/admin/settings").get_data(as_text=True)
        self.assertIn("Allow Dante to schedule appointments for me", page)
        self.assertIn("Instructions for scheduling", page)
        r = self.c.post("/admin/settings", data={"csrf_token": self.tok("/admin/settings"),
                                                 "present_scheduling_enabled": "1", "scheduling_enabled": "true",
                                                 "scheduling_rules": RULES,
                                                 "section": "private-details"})
        self.assertIn(r.status_code, (200, 302))
        S.refresh(self.cfg, self.db, force=True)
        self.assertTrue(self.cfg.scheduling_enabled)
        self.assertEqual(self.cfg.scheduling_rules, RULES)
        log = json.dumps([dict(a) for a in self.db.query("SELECT detail FROM audit_log")])
        self.assertNotIn("weekday", log.lower())
