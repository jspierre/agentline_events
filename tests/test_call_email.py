import json
import re
import tempfile
import time
import unittest

import pyotp

from agentline_bridge import auth, settings as S
from agentline_bridge.db import Database
from agentline_bridge.mailer import Mailer, build_call_email, pretty_number
from agentline_bridge.web import create_app
from tests.helpers import BridgeUnderTest, FakeChatGPTReceiver, make_config, new_secret, reset_database
from tests import test_agentline_webhook as _base

SMTP = dict(smtp_host="smtp.test", smtp_from="dante@example.com", call_email_to="john@example.com")


def call_env(eid="evt_call_1", etype="call.completed", turns=3):
    p = {"call_id": "call_9", "status": "completed", "direction": "inbound", "from_number": "+15045550123",
         "to_number": "+12105550000", "duration_seconds": 121,
         "transcript": [{"role": "agent" if i % 2 == 0 else "human", "text": f"line {i}"} for i in range(turns)]}
    if etype == "call.failed":
        p = {"call_id": "call_9", "from_number": "+15045550123", "failure_reason": "no-answer"}
    return {"event_type": etype, "event_id": eid, "agent_id": "agt_test", "created_at": "2026-12-12T07:00:00Z",
            "payload": p}


class FakeSMTP:
    def __init__(self, fail_times=0):
        self.sent, self.fail_times = [], fail_times

    def __call__(self, cfg, to, subject, body):
        if self.fail_times:
            self.fail_times -= 1
            raise OSError("connection refused")
        self.sent.append((to, subject, body))


class CallRouting(unittest.TestCase):
    post = _base.Receiver.post
    tearDown = _base.Receiver.tearDown

    def setUp(self):
        _base.Receiver.setUp(self)
        self.bridge.rpc("events/subscribe", {"name": "call.completed", "arguments": {},
                                             "delivery": {"mode": "webhook", "url": self.rx.url,
                                                          "secret": self.rx.secret}})
        self.smtp = FakeSMTP()
        self.mailer = Mailer(self.cfg, self.bridge.app.db, sender=self.smtp)

    def set(self, **kw):
        for k, v in kw.items():
            S.put(self.cfg, self.bridge.app.db, k, v, "test")

    def deliveries(self):
        return self.bridge.app.db.one("SELECT COUNT(*) c FROM deliveries d JOIN events e ON e.event_id=d.event_id "
                                      "WHERE e.name='call.completed'")["c"]

    def test_default_goes_to_dante_only(self):
        self.assertEqual(self.post(call_env())[0], 200)
        self.assertEqual(self.deliveries(), 1)
        self.mailer.run_once()
        self.assertEqual(self.smtp.sent, [])

    def test_email_only(self):
        self.set(**SMTP, call_routing="email")
        s, b = self.post(call_env())
        self.assertEqual((s, b["duplicate"]), (200, False))
        self.assertEqual(self.deliveries(), 0)  # Dante not told
        self.mailer.run_once()
        to, subject, body = self.smtp.sent[0]
        self.assertEqual(to, "john@example.com")
        self.assertEqual(subject, "Call from +1 504-555-0123 (2 min 01 s)")
        self.assertIn("Caller: line 1", body)
        self.assertIn("Damon: line 0", body)
        outcome = self.bridge.app.db.one("SELECT outcome FROM webhook_receipts ORDER BY id DESC LIMIT 1")["outcome"]
        self.assertEqual(outcome, "emailed")
        # AgentLine retry: no second email
        self.assertEqual(self.post(call_env())[1]["duplicate"], True)
        self.mailer.run_once()
        self.assertEqual(len(self.smtp.sent), 1)

    def test_both(self):
        self.set(**SMTP, call_routing="both")
        self.post(call_env())
        self.mailer.run_once()
        self.assertEqual((self.deliveries(), len(self.smtp.sent)), (1, 1))

    def test_email_without_smtp_falls_back_to_dante(self):
        self.set(call_routing="email")
        self.post(call_env())
        self.assertEqual(self.deliveries(), 1)

    def test_missed_call_email_and_call_received_quiet(self):
        self.set(**SMTP, call_routing="email")
        self.post(call_env(eid="evt_f", etype="call.failed"))
        self.post({"event_type": "call.received", "event_id": "evt_r", "agent_id": "agt_test",
                   "payload": {"call_id": "c", "from": "+15045550123"}})
        self.mailer.run_once()
        self.assertEqual([s for _, s, _ in self.smtp.sent], ["Missed call from +1 504-555-0123"])

    def test_full_transcript_in_email_but_capped_for_dante(self):
        self.set(**SMTP, call_routing="both")
        self.post(call_env(turns=120))
        self.mailer.run_once()
        self.assertIn("line 119", self.smtp.sent[0][2])
        data = json.loads(self.bridge.app.db.one("SELECT data_json FROM events WHERE name='call.completed'")["data_json"])
        self.assertEqual(len(data["transcript"]), 60)

    def test_retry_then_dead(self):
        self.set(**SMTP, call_routing="email", max_attempts=2)
        self.mailer.sender = FakeSMTP(fail_times=5)
        self.post(call_env())
        self.mailer.run_once()
        db = self.bridge.app.db
        db.execute("UPDATE email_outbox SET next_attempt_at=0")
        self.mailer.run_once()
        row = db.one("SELECT status, attempts, last_error FROM email_outbox")
        self.assertEqual((row["status"], row["attempts"]), ("dead", 2))
        self.assertIn("connection refused", row["last_error"])


class EmailContent(unittest.TestCase):
    def test_numbers_and_time(self):
        cfg = make_config(tempfile.mkdtemp())
        self.assertEqual(pretty_number("+12105701340"), "+1 210-570-1340")
        subj, body = build_call_email("call.completed", {"from": "+15042501616", "durationSeconds": 45,
                                                         "occurredAt": "2026-12-12T07:00:00Z"}, [], cfg)
        self.assertEqual(subj, "Call from +1 504-250-1616 (45 s)")
        self.assertIn("Sat Dec 12, 2026 at 1:00 AM CST", body)
        self.assertIn("(no transcript)", body)


class FromHeader(unittest.TestCase):
    def capture(self, **kw):
        import smtplib
        from unittest import mock
        from agentline_bridge.mailer import send_message
        cfg = make_config(tempfile.mkdtemp(), smtp_host="smtp.test", smtp_security="none",
                          smtp_from="dante@example.com", **kw)
        with mock.patch.object(smtplib, "SMTP") as m:
            send_message(cfg, "john@example.com", "s", "b")
        return m.return_value.send_message.call_args[0][0]["From"]

    def test_from_name(self):
        from email.utils import parseaddr
        self.assertEqual(self.capture(smtp_from_name="Dante Gateway"), "Dante Gateway <dante@example.com>")
        self.assertEqual(parseaddr(self.capture(smtp_from_name='John "JLS" Saint Pierre')),
                         ('John "JLS" Saint Pierre', "dante@example.com"))
        self.assertEqual(self.capture(smtp_from_name=""), "dante@example.com")

    def test_name_rejects_header_injection(self):
        with self.assertRaises(S.SettingError):
            S.parse(S.BY_NAME["smtp_from_name"], "Dante" + chr(13) + chr(10) + "Bcc: x@example.com")


class SettingsPanel(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(self.tmp.name)
        self.db = Database(self.cfg.db_url)
        if self.cfg.database_url:
            reset_database(self.db)
        self.app = create_app(self.cfg, db=self.db)
        self.c = self.app.test_client()
        uri = auth.create_user(self.cfg, self.db, "john", "correct horse battery")
        totp = pyotp.TOTP(re.search(r"secret=([A-Z2-7]+)", uri).group(1))
        tok = lambda h: re.search(r'name="csrf_token" value="([^"]+)"', h).group(1)  # noqa: E731
        self.tok = tok
        self.c.post("/admin/login", data={"csrf_token": tok(self.c.get("/admin/login").get_data(as_text=True)),
                                          "username": "john", "password": "correct horse battery"})
        self.c.post("/admin/totp", data={"csrf_token": tok(self.c.get("/admin/totp").get_data(as_text=True)),
                                         "code": totp.now()})

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def save(self, **form):
        page = self.c.get("/admin/settings").get_data(as_text=True)
        for name in S.RECIPIENTS:  # an address typed in = "Use the account email" unticked
            if name in form:
                form[f"present_{name}"] = "1"
        return self.c.post("/admin/settings", data={"csrf_token": self.tok(page), **form})

    def test_page_lists_every_setting(self):
        html = self.c.get("/admin/settings").get_data(as_text=True)
        for s in [x for x in S.SETTINGS if x.name not in S.IN_CRM]:
            self.assertIn(f'name="{s.name}"', html, s.name)
        self.assertIn("More options", html)

    def test_email_routing_needs_smtp(self):
        r = self.save(call_routing="email")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.cfg.call_routing, "dante")
        r = self.save(call_routing="email", smtp_host="smtp.test", smtp_from="d@example.com",
                      call_email_to="j@example.com", smtp_password="pw-123")
        self.assertEqual(r.status_code, 302)
        self.assertEqual((self.cfg.call_routing, self.cfg.smtp_password), ("email", "pw-123"))
        stored = self.db.one("SELECT value FROM settings WHERE name='smtp_password'")["value"]
        self.assertNotIn("pw-123", stored)
        audit = self.c.get("/admin/audit").get_data(as_text=True)
        self.assertIn("setting.change", audit)
        self.assertNotIn("pw-123", audit)
        self.assertNotIn("pw-123", self.c.get("/admin/settings").get_data(as_text=True))

    def test_validation_and_reset(self):
        self.assertEqual(self.save(smtp_port="70000").status_code, 400)
        self.assertEqual(self.save(event_retention_days="7", present_store_raw_webhooks="1").status_code, 302)
        self.assertEqual((self.cfg.event_retention_days, self.cfg.store_raw_webhooks), (7, False))
        self.save(reset_event_retention_days="1")
        self.assertEqual(self.cfg.event_retention_days, 30)

    def test_change_reaches_other_process(self):
        other = make_config(self.tmp.name)  # e.g. the worker's own Config
        other.data_key = self.cfg.data_key
        S.refresh(other, self.db, force=True)
        self.save(callback_timeout_s="4", call_email_to="j@example.com")
        S._st(other)["at"] = 0  # skip the 3 s throttle
        S.refresh(other, self.db)
        self.assertEqual((other.callback_timeout_s, other.call_to), (4, "j@example.com"))

    def test_test_email_and_email_page(self):
        self.save(smtp_host="smtp.test", smtp_from="d@example.com", call_email_to="j@example.com")
        page = self.c.get("/admin/settings").get_data(as_text=True)
        r = self.c.post("/admin/settings/test-email", data={"csrf_token": self.tok(page)})
        self.assertEqual(r.status_code, 302)
        self.assertIn("Dante Gateway: test email", self.c.get("/admin/emails").get_data(as_text=True))
