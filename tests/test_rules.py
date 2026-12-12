"""Outgoing rules: daily limit, loop protection, quiet hours, links (send_rules.py)."""
import datetime as dt
import time
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from agentline_bridge import contacts as C, send_rules as R, settings as S
import tests.test_gatekeeper as TG
from tests.test_gatekeeper import OWNER, Base

ANN = "+15045550120"


class Links(unittest.TestCase):
    def cfg(self, **kw):
        from tests.helpers import make_config
        import tempfile
        c = make_config(tempfile.mkdtemp())
        for k, v in kw.items():
            setattr(c, k, v)
        return c

    def test_find_and_classify(self):
        hosts = [lk["host"] for lk in R.links("see https://www.Example.com/a?b=1, and docs.python.org. Mail me at a@b.com")]
        self.assertEqual(hosts, ["example.com", "docs.python.org"])  # an email address isn't a link
        self.assertEqual(R.shorteners("go to bit.ly/xyz now"), ["bit.ly"])
        cfg = self.cfg()
        self.assertEqual(R.link_reasons(cfg, "https://example.com"), [])
        self.assertIn("raw IP", R.link_reasons(cfg, "http://192.168.1.9/login")[0])
        self.assertIn("look-alike", R.link_reasons(cfg, "https://xn--pple-43d.com")[0])
        self.assertIn("user name", R.link_reasons(cfg, "https://paypal.com@evil.example.net/x")[0])
        cfg = self.cfg(link_policy="unlisted", link_allowlist=["example.com"])
        self.assertEqual(R.link_reasons(cfg, "https://www.example.com and shop.example.com"), [])
        self.assertIn("isn't on your list", R.link_reasons(cfg, "https://other.org")[0])
        self.assertEqual(R.link_reasons(self.cfg(link_policy="off"), "http://10.0.0.1"), [])

    def test_quiet_window(self):
        tz = ZoneInfo("America/Chicago")
        cfg = self.cfg(quiet_hours_enabled=True, quiet_start="21:00", quiet_end="08:00", timezone="America/Chicago")
        at = lambda h, m=0: dt.datetime(2026, 12, 12, h, m, tzinfo=tz).timestamp()
        self.assertIsNone(R.quiet_until(cfg, at(12)))
        self.assertEqual(R.quiet_until(cfg, at(22)), dt.datetime(2026, 12, 13, 8, 0, tzinfo=tz))
        self.assertEqual(R.quiet_until(cfg, at(6, 30)), dt.datetime(2026, 12, 12, 8, 0, tzinfo=tz))
        cfg.quiet_start, cfg.quiet_end = "13:00", "14:00"  # a daytime window
        self.assertEqual(R.quiet_until(cfg, at(13, 30)), dt.datetime(2026, 12, 12, 14, 0, tzinfo=tz))
        self.assertIsNone(R.quiet_until(cfg, at(14)))

    def test_time_setting(self):
        self.assertEqual(S.parse(S.BY_NAME["quiet_start"], "9:05"), "09:05")
        with self.assertRaises(S.SettingError):
            S.parse(S.BY_NAME["quiet_start"], "25:00")


class Rules(Base):
    def setUp(self):
        super().setUp()
        self.ann = C.create(self.db, {"name": "Ann", "phones": [ANN]}, "admin:john")

    def sms(self, body, to=None):
        return self.tool("send_sms", contact_id=to or self.ann["id"], body=body)

    def test_daily_limit(self):
        S.put(self.cfg, self.db, "per_contact_per_day", 2, "test")
        self.assertEqual(self.sms("one")["structuredContent"]["status"], "sent")
        self.assertEqual(self.sms("two")["structuredContent"]["status"], "sent")
        r = self.sms("three")
        self.assertTrue(r["isError"])
        self.assertEqual(r["structuredContent"]["error"], "daily_limit")
        for i in range(3):  # John is exempt
            self.assertEqual(self.sms(f"hi {i}", to=self.owner["id"])["structuredContent"]["status"], "sent")

    def test_loop_pauses_both_ways_and_lifts(self):
        S.put(self.cfg, self.db, "loop_texts", 3, "test")
        for i in range(3):
            self.assertEqual(self.text_in(ANN, f"auto reply {i}"), "accepted")
            self.assertEqual(self.sms(f"answer {i}")["structuredContent"]["status"], "sent")
        r = self.sms("answer 3")
        self.assertEqual(r["structuredContent"]["error"], "loop_paused")
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM email_outbox WHERE subject LIKE 'Texts paused: possible%'")["n"], 1)
        self.assertEqual(self.text_in(ANN, "auto reply 4"), "loop_paused")  # their texts don't wake the assistant
        self.assertEqual(self.sms("again")["structuredContent"]["error"], "loop_paused")
        self.assertEqual(R.lift(self.db, ANN, "admin:john"), 1)
        self.db.execute("UPDATE sms_outbox SET created_at=created_at-3600")
        self.db.execute("UPDATE webhook_receipts SET received_at=received_at-3600")
        self.assertEqual(self.sms("back to normal")["structuredContent"]["status"], "sent")

    def test_shortener_refused_and_suspicious_link_held(self):
        self.assertEqual(self.sms("see bit.ly/abc")["structuredContent"]["error"], "link_shortener")
        r = self.sms("log in at http://203.0.113.5/login")["structuredContent"]
        self.assertEqual(r["status"], "held")
        self.assertIn("raw IP", r["detail"])
        self.assertEqual(self.sms("details: https://example.com/party")["structuredContent"]["status"], "sent")

    def test_quiet_hours_schedule_then_send(self):
        S.put(self.cfg, self.db, "quiet_hours_enabled", True, "test")
        soon = dt.datetime.now(ZoneInfo(self.cfg.timezone)) + dt.timedelta(hours=2)
        with mock.patch.object(R, "quiet_until", return_value=soon):
            r = self.sms("good night")["structuredContent"]
            self.assertEqual(r["status"], "scheduled")
            self.assertEqual(self.al.sent, [])
            # They texted just now: a reply goes straight out.
            self.text_in(ANN, "you up?")
            self.assertEqual(self.sms("yes")["structuredContent"]["status"], "sent")
            # John isn't subject to quiet hours by default.
            self.assertEqual(self.sms("hi", to=self.owner["id"])["structuredContent"]["status"], "sent")
        row = self.db.one("SELECT * FROM sms_outbox WHERE body='good night'")
        self.assertEqual((row["status"], row["next_attempt_at"]), ("pending", int(soon.timestamp())))
        self.send()
        self.assertEqual(self.db.one("SELECT status FROM sms_outbox WHERE id=?", (row["id"],))["status"], "pending")
        self.db.execute("UPDATE sms_outbox SET next_attempt_at=? WHERE id=?", (int(time.time()) - 1, row["id"]))
        self.send()
        self.assertEqual(self.db.one("SELECT status FROM sms_outbox WHERE id=?", (row["id"],))["status"], "sent")

    def test_scheduled_text_dropped_if_contact_changes(self):
        S.put(self.cfg, self.db, "quiet_hours_enabled", True, "test")
        later = dt.datetime.now(ZoneInfo(self.cfg.timezone)) + dt.timedelta(hours=1)
        with mock.patch.object(R, "quiet_until", return_value=later):
            self.sms("tomorrow")
        TG.G.set_status(self.db, self.cfg, self.ann["id"], "reject", "admin:john")
        self.db.execute("UPDATE sms_outbox SET next_attempt_at=0 WHERE body='tomorrow'")
        self.send()
        row = self.db.one("SELECT status, last_error FROM sms_outbox WHERE body='tomorrow'")
        self.assertEqual(row["status"], "failed")
        self.assertIn("no longer allowed", row["last_error"])


class RulesPanel(TG.Panel):
    test_approvals_page_and_buttons = test_status_change_in_edit_form_resolves = None

    def test_scheduled_cancel_and_pause_lift(self):
        S.put(self.cfg, self.db, "quiet_hours_enabled", True, "test")
        ann = C.create(self.db, {"name": "Ann", "phones": [ANN]}, "admin:john")
        later = dt.datetime.now(ZoneInfo(self.cfg.timezone)) + dt.timedelta(hours=1)
        with mock.patch.object(R, "quiet_until", return_value=later):
            self.tool("send_sms", contact_id=ann["id"], body="morning text")
        page = self.c.get("/admin/texts?status=scheduled").get_data(as_text=True)
        self.assertIn("morning text", page)
        rid = self.db.one("SELECT id FROM sms_outbox WHERE body='morning text'")["id"]
        self.c.post(f"/admin/texts/{rid}/cancel", data={"csrf_token": self.tok("/admin/texts")})
        self.assertEqual(self.db.one("SELECT status FROM sms_outbox WHERE id=?", (rid,))["status"], "failed")
        now = int(time.time())
        self.db.execute("INSERT INTO send_pauses(number, contact_id, reason, created_at, until_at) VALUES (?,?,?,?,?)",
                        (ANN, ann["id"], "loop", now, now + 3600))
        self.assertIn("possible loop", self.c.get(f"/admin/contacts/{ann['id']}").get_data(as_text=True))
        self.c.post(f"/admin/contacts/{ann['id']}/lift-pause", data={"csrf_token": self.tok("/admin/texts")})
        self.assertIsNone(R.paused(self.db, ANN))
