"""Account email (v0.25.0): adopted from the call address, changed with a confirmation link, and the
default for every notification address in System settings."""
import re
import tempfile
import time
import unittest

import pyotp

from agentline_bridge import auth
from agentline_bridge import settings as S
from agentline_bridge.backup import neutralize
from agentline_bridge.db import Database
from agentline_bridge.web import create_app
from tests.helpers import make_config, reset_database

PW = "correct horse battery"
SMTP = dict(smtp_host="smtp.test", smtp_from="gw@example.com")


def csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


class AccountEmailTests(unittest.TestCase):
    def setUp(self, **cfg_kw):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(self.tmp.name, **(cfg_kw or dict(SMTP, call_email_to="john@example.com")))
        self.db = Database(self.cfg.db_url)
        if self.cfg.database_url:
            reset_database(self.db)
        self.app = create_app(self.cfg, db=self.db)
        self.c = self.app.test_client()
        uri = auth.create_user(self.cfg, self.db, "john", PW)
        self.totp = pyotp.TOTP(re.search(r"secret=([A-Z2-7]+)", uri).group(1))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def login(self):
        self.db.execute("UPDATE admin_users SET totp_last_step=?", (int(time.time() // 30) - 2,))
        tok = csrf(self.c.get("/admin/login").get_data(as_text=True))
        self.c.post("/admin/login", data={"csrf_token": tok, "username": "john", "password": PW})
        tok = csrf(self.c.get("/admin/totp").get_data(as_text=True))
        self.assertEqual(self.c.post("/admin/totp", data={"csrf_token": tok, "code": self.totp.now()}).status_code, 302)

    def post_account(self, **form):
        tok = csrf(self.c.get("/admin/account").get_data(as_text=True))
        return self.c.post("/admin/account", data={"csrf_token": tok, **form})

    def mails(self):
        return self.db.query("SELECT to_addr, subject, body FROM email_outbox ORDER BY id")

    def owner_email(self):
        return self.db.one("SELECT email FROM admin_users WHERE username='john'")["email"]

    # --- adoption -------------------------------------------------------------

    def test_call_address_adopted_as_account_email(self):
        self.assertEqual(self.owner_email(), "john@example.com")
        self.assertEqual(self.cfg.account_email, "john@example.com")
        for name in S.RECIPIENTS:
            self.assertEqual(getattr(self.cfg, name), "", name)  # all "use the account email"
        self.assertEqual((self.cfg.call_to, self.cfg.approval_to, self.cfg.alert_to), ("john@example.com",) * 3)
        self.assertTrue(self.db.one("SELECT id FROM audit_log WHERE action='admin.email_adopted'"))

    def test_adoption_keeps_a_different_approval_address(self):
        self.tearDown()
        self.setUp(**dict(SMTP, call_email_to="john@example.com", approval_email_to="ops@example.com"))
        self.assertEqual(self.owner_email(), "john@example.com")
        self.assertEqual(self.cfg.call_email_to, "")
        # Before: approvals to ops, alerts (blank) fell back to approvals. Unchanged after.
        self.assertEqual((self.cfg.approval_email_to, self.cfg.alert_email_to), ("ops@example.com",) * 2)

    def test_no_adoption_without_an_address(self):
        self.tearDown()
        self.setUp(**SMTP)
        self.assertIsNone(self.owner_email())
        self.assertEqual(self.cfg.call_to, "")

    # --- System settings: "Use the account email" ------------------------------

    def save(self, **form):
        tok = csrf(self.c.get("/admin/settings").get_data(as_text=True))
        return self.c.post("/admin/settings", data={"csrf_token": tok, **form})

    def test_settings_checkbox(self):
        self.login()
        html = self.c.get("/admin/settings").get_data(as_text=True)
        self.assertRegex(html, r'name="use_account_call_email_to" value="1" checked')
        self.assertIn("Use the account email", html)
        # Unticked with no address: refused.
        r = self.save(present_call_email_to="1", call_email_to="")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.cfg.call_email_to, "")
        # Unticked with an address: that address.
        self.assertEqual(self.save(present_alert_email_to="1", alert_email_to="ops@example.com").status_code, 302)
        self.assertEqual(self.cfg.alert_to, "ops@example.com")
        html = self.c.get("/admin/settings").get_data(as_text=True)
        self.assertRegex(html, r'name="use_account_alert_email_to" value="1" >')
        # Ticked again: back to the account email, even with the old address still in the box.
        self.save(present_alert_email_to="1", use_account_alert_email_to="1", alert_email_to="ops@example.com")
        self.assertEqual((self.cfg.alert_email_to, self.cfg.alert_to), ("", "john@example.com"))

    # --- changing the account email -----------------------------------------

    def test_change_with_confirmation_link(self):
        self.login()
        self.assertEqual(self.post_account(action="email", new_email="new@example.com",
                                           current="wrong password!!").status_code, 200)
        self.assertEqual(self.mails(), [])
        r = self.post_account(action="email", new_email="new@example.com", current=PW)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.owner_email(), "john@example.com")  # not yet
        m = self.mails()
        self.assertEqual([x["to_addr"] for x in m], ["new@example.com", "john@example.com"])
        self.assertIn("requested", m[1]["subject"])
        self.assertNotIn("/confirm-email/", m[1]["body"])  # the old address never gets the link
        link = re.search(r"https?://\S+/admin/confirm-email/(\S+)", m[0]["body"])
        path = "/admin/confirm-email/" + link.group(1)
        self.assertIsNone(self.db.one("SELECT id FROM admin_users WHERE email_token_hash=?", (link.group(1),)))
        self.assertIn("Waiting for confirmation", self.c.get("/admin/account").get_data(as_text=True))
        # Opening the link (GET) changes nothing; a scanner can't confirm it.
        other = self.app.test_client()  # not signed in
        page = other.get(path)
        self.assertEqual(page.status_code, 200)
        self.assertIn("new@example.com", page.get_data(as_text=True))
        self.assertEqual(self.owner_email(), "john@example.com")
        r = other.post(path, data={"csrf_token": csrf(page.get_data(as_text=True))})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.owner_email(), "new@example.com")
        self.assertEqual((self.cfg.account_email, self.cfg.approval_to), ("new@example.com",) * 2)
        m = self.mails()[2:]
        self.assertEqual(sorted(x["to_addr"] for x in m), ["john@example.com", "new@example.com"])
        self.assertTrue(self.db.one("SELECT id FROM audit_log WHERE action='admin.email_changed'"))
        # Single use.
        self.assertEqual(other.get(path).status_code, 400)
        self.assertEqual(other.post(path, data={"csrf_token": csrf(page.get_data(as_text=True))}).status_code, 400)

    def test_expired_cancelled_and_replaced_links(self):
        self.login()
        self.post_account(action="email", new_email="a@example.com", current=PW)
        first = re.search(r"/admin/confirm-email/(\S+)", self.mails()[0]["body"]).group(0)
        self.db.execute("UPDATE admin_users SET email_token_sent_at=0")
        self.post_account(action="email", new_email="b@example.com", current=PW)
        self.assertEqual(self.c.get(first).status_code, 400)  # replaced by the newer request
        second = re.search(r"/admin/confirm-email/(\S+)", self.mails()[2]["body"]).group(0)
        self.db.execute("UPDATE admin_users SET email_token_expires=?", (int(time.time()) - 1,))
        self.assertEqual(self.c.get(second).status_code, 400)  # expired
        self.db.execute("UPDATE admin_users SET email_token_expires=?", (int(time.time()) + 60,))
        self.assertEqual(self.c.get(second).status_code, 200)
        self.post_account(action="cancel_email")
        self.assertEqual(self.c.get(second).status_code, 400)  # cancelled
        self.assertEqual(self.owner_email(), "john@example.com")

    def test_refusals(self):
        self.login()
        for bad in ("not-an-address", "john@example.com"):
            self.post_account(action="email", new_email=bad, current=PW)
        self.assertEqual(self.mails(), [])
        self.post_account(action="email", new_email="a@example.com", current=PW)
        self.post_account(action="email", new_email="b@example.com", current=PW)  # within a minute
        self.assertEqual(len(self.mails()), 2)

    def test_needs_smtp(self):
        S.put(self.cfg, self.db, "smtp_host", "", "test")
        self.login()
        self.assertIn("isn't set up yet", self.c.get("/admin/account").get_data(as_text=True))
        self.post_account(action="email", new_email="a@example.com", current=PW)
        self.assertIsNone(self.db.one("SELECT email_pending FROM admin_users")["email_pending"])

    def test_password_change_sends_notice(self):
        self.login()
        self.post_account(action="password", current=PW, new="another long password", confirm="another long password")
        m = self.mails()
        self.assertEqual([(x["to_addr"], x["subject"].split(": ")[-1]) for x in m],
                         [("john@example.com", "password changed")])

    def test_cli_set_email_and_restore_drill(self):
        auth.set_email(self.cfg, self.db, "john", "cli@example.com")
        self.assertEqual((self.owner_email(), self.cfg.account_email), ("cli@example.com",) * 2)
        with self.assertRaises(auth.AuthError):
            auth.set_email(self.cfg, self.db, "john", "nope")
        neutralize(self.db, self.cfg)
        self.assertIsNone(self.owner_email())
        self.assertEqual(self.cfg.call_to, "")


if __name__ == "__main__":
    unittest.main()
