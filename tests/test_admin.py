import io
import logging
import re
import tempfile
import time
import unittest

import pyotp

from agentline_bridge import auth
from agentline_bridge.db import Database
from agentline_bridge.web import create_app
from tests.helpers import make_config, reset_database

PW = "correct horse battery"


def csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


class AdminTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(self.tmp.name)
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

    def login_password(self, pw=PW, user="john"):
        tok = csrf(self.c.get("/admin/login").get_data(as_text=True))
        return self.c.post("/admin/login", data={"csrf_token": tok, "username": user, "password": pw})

    def login_totp(self, code=None):
        tok = csrf(self.c.get("/admin/totp").get_data(as_text=True))
        return self.c.post("/admin/totp", data={"csrf_token": tok, "code": code or self.totp.now()})

    def login(self):
        # Pretend the last used code is older than the current one, so repeated logins
        # within one 30 s window in a test aren't refused as replays.
        self.db.execute("UPDATE admin_users SET totp_last_step=? WHERE username='john'",
                        (int(time.time() // 30) - 2,))
        self.assertEqual(self.login_password().status_code, 302)
        r = self.login_totp()
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/admin/"))

    def test_full_login_and_pages(self):
        self.assertEqual(self.c.get("/admin/").status_code, 302)  # not signed in
        self.login()
        for path in ("/admin/", "/admin/subscriptions", "/admin/deliveries", "/admin/receipts", "/admin/calls",
                     "/admin/audit", "/admin/account", "/admin/deliveries?status=dead"):
            r = self.c.get(path)
            self.assertEqual(r.status_code, 200, path)
        self.assertIn("admin.login", self.c.get("/admin/audit").get_data(as_text=True))

    def test_wrong_password_and_unknown_user(self):
        self.assertEqual(self.login_password("nope nope nope").status_code, 401)
        self.assertEqual(self.login_password(user="mallory").status_code, 401)
        self.assertEqual(self.c.get("/admin/totp").status_code, 302)  # no pending login

    def test_totp_required_and_single_use(self):
        self.login_password()
        self.assertEqual(self.login_totp("000000").status_code, 401)
        code = self.totp.now()
        self.assertEqual(self.login_totp(code).status_code, 302)
        self.c.post("/admin/logout", data={"csrf_token": csrf(self.c.get("/admin/").get_data(as_text=True))})
        self.login_password()
        self.assertEqual(self.login_totp(code).status_code, 401)  # replayed code refused

    def test_throttle_and_fail2ban_line(self):
        log = logging.getLogger("bridge")
        buf = io.StringIO()
        h = logging.StreamHandler(buf)
        log.addHandler(h)
        try:
            for _ in range(self.cfg.login_max_failures):
                self.login_password("wrong password!!")
            r = self.login_password()  # even the right password is refused while throttled
        finally:
            log.removeHandler(h)
        self.assertEqual(r.status_code, 429)
        self.assertRegex(buf.getvalue(), r"admin login failed from 127\.0\.0\.1 stage=password")

    def test_csrf_enforced(self):
        r = self.c.post("/admin/login", data={"username": "john", "password": PW})
        self.assertEqual(r.status_code, 400)
        self.login()
        self.assertEqual(self.c.post("/admin/logout").status_code, 400)

    def test_session_idle_timeout_and_password_change_signs_out(self):
        self.login()
        with self.c.session_transaction() as s:
            s["seen"] = time.time() - self.cfg.admin_session_idle_s - 1
        self.assertEqual(self.c.get("/admin/").status_code, 302)
        self.login()
        auth.set_password(self.db, "john", "another long password")  # e.g. from the CLI
        self.assertEqual(self.c.get("/admin/").status_code, 302)

    def test_top_bar_menus(self):
        self.login()
        html = self.c.get("/admin/texts").get_data(as_text=True)
        header = html[html.index("<header>"):html.index("</header>")]
        for label in ("Logs", "Settings", "Account", "Texts sent", "AgentLine webhooks", "Audit log",
                      "Incoming call script", "Outgoing call script", "App subscriptions", "System settings",
                      "Sign out"):
            self.assertIn(label, header)
        self.assertNotIn("john", header)  # the login name isn't shown in the top bar
        self.assertIn('class="menu-btn on"', header)  # Logs is highlighted on a log page
        self.assertNotIn("<script", html)

    def _rename(self, new, pw=PW):
        tok = csrf(self.c.get("/admin/account").get_data(as_text=True))
        return self.c.post("/admin/account", data={"csrf_token": tok, "action": "rename",
                                                   "new_username": new, "current": pw})

    def test_rename_from_account_page(self):
        self.login()
        self.assertIn("john", self.c.get("/admin/account").get_data(as_text=True))
        r = self._rename("q7.harbor")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/admin/login", r.headers["Location"])
        self.assertEqual(self.c.get("/admin/").status_code, 302)  # signed out
        self.assertEqual(self.login_password().status_code, 401)  # old name no longer works
        self.db.execute("UPDATE admin_users SET totp_last_step=? WHERE username='q7.harbor'",
                        (int(time.time() // 30) - 2,))
        self.assertEqual(self.login_password(user="q7.harbor").status_code, 302)
        self.assertEqual(self.login_totp().status_code, 302)  # same authenticator secret
        row = self.db.one("SELECT actor, detail FROM audit_log WHERE action='admin.rename'")
        self.assertEqual(row["actor"], "john")
        self.assertIn("q7.harbor", row["detail"])

    def test_rename_refusals(self):
        auth.create_user(self.cfg, self.db, "dana", PW)
        self.login()
        for bad in ("ab", "has space", "x" * 65, "john", "Dana", "dana"):
            self.assertEqual(self._rename(bad).status_code, 200, bad)
        self.assertEqual(self._rename("q7.harbor", pw="wrong password!!").status_code, 200)
        self.assertIsNotNone(self.db.one("SELECT id FROM admin_users WHERE username='john'"))
        self.assertIsNone(self.db.one("SELECT id FROM admin_users WHERE username='q7.harbor'"))
        self.assertEqual(self.c.get("/admin/").status_code, 200)  # still signed in

    def test_rename_cli_function(self):
        self.login()
        auth.rename_user(self.db, "john", "  q7.harbor ")
        self.assertEqual(self.c.get("/admin/").status_code, 302)  # sessions signed out
        self.assertIsNotNone(self.db.one("SELECT id FROM admin_users WHERE username='q7.harbor'"))
        with self.assertRaises(auth.AuthError):
            auth.rename_user(self.db, "nobody", "someone")

    def test_disabled_user(self):
        auth.set_disabled(self.db, "john", True)
        self.assertEqual(self.login_password().status_code, 401)

    def test_retry_dead_delivery_is_audited(self):
        self.login()
        page = self.c.get("/admin/deliveries").get_data(as_text=True)
        r = self.c.post("/admin/deliveries/999/retry", data={"csrf_token": csrf(page)})
        self.assertEqual(r.status_code, 302)
        self.assertIn("delivery.retry", self.c.get("/admin/audit").get_data(as_text=True))

    def test_security_headers_and_totp_encrypted(self):
        r = self.c.get("/admin/login")
        self.assertIn("frame-ancestors 'none'", r.headers["Content-Security-Policy"])
        self.assertEqual(r.headers["X-Frame-Options"], "DENY")
        row = self.db.one("SELECT totp_secret_enc FROM admin_users WHERE username='john'")
        self.assertNotIn(self.totp.secret, row["totp_secret_enc"])
        self.assertEqual(auth.decrypt(self.cfg, row["totp_secret_enc"]), self.totp.secret)

    def test_redirects_use_public_address_behind_proxy(self):
        # Apache's [P] proxy sends Host 127.0.0.1:8791 plus X-Forwarded-* headers.
        r = self.c.get("/admin", headers={"Host": "127.0.0.1:8791", "X-Forwarded-For": "203.0.113.5",
                                          "X-Forwarded-Host": "evil.example"})
        self.assertIn(r.status_code, (301, 308))
        self.assertEqual(r.headers["Location"], "https://dante.jlssrv.com/admin/")

    def test_login_over_https_like_a_browser(self):
        # Behind Apache the app sees HTTPS; Flask-WTF then also checks the Referer,
        # which browsers only send if Referrer-Policy allows it for same-origin requests.
        c = self.app.test_client()
        base = "https://dante.jlssrv.com"
        page = c.get("/admin/login", base_url=base)
        self.assertEqual(page.headers["Referrer-Policy"], "same-origin")
        r = c.post("/admin/login", base_url=base, headers={"Referer": base + "/admin/login"},
                   data={"csrf_token": csrf(page.get_data(as_text=True)), "username": "john", "password": PW})
        self.assertEqual(r.status_code, 302)

    def test_end_subscription(self):
        now = int(time.time())
        self.db.execute("INSERT INTO subscriptions(id, principal, name, arguments_json, url, secret, created_at, "
                        "refreshed_at, expires_at, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        ("sub_x", "owner", "sms.received", "{}", "https://example.com/cb", "whsec_x", now, now,
                         now + 3600, "active"))
        self.login()
        page = self.c.get("/admin/subscriptions").get_data(as_text=True)
        self.c.post("/admin/subscriptions/sub_x/end", data={"csrf_token": csrf(page)})
        self.assertEqual(self.db.one("SELECT status FROM subscriptions WHERE id='sub_x'")["status"], "cancelled")
        self.assertIn("subscription.end", self.c.get("/admin/audit").get_data(as_text=True))

    def test_short_password_rejected(self):
        with self.assertRaises(auth.AuthError):
            auth.create_user(self.cfg, self.db, "x", "short")


class SqliteImport(unittest.TestCase):
    def test_imports_v0_database(self):
        import os
        import shutil
        import sqlite3
        src = next((p for p in ("/var/lib/agentline-bridge/bridge.db", "/root/agentline-bridge-final-at-cutover.db")
                    if os.access(p, os.R_OK)), "")
        if not src:
            self.skipTest("no readable production database on this machine")
        tmp = tempfile.mkdtemp()
        copy = os.path.join(tmp, "v0.db")
        s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        d = sqlite3.connect(copy)
        s.backup(d)
        s.close(); d.close()
        cfg = make_config(tmp)
        db = Database(cfg.db_url)
        if cfg.database_url:
            reset_database(db)
        from agentline_bridge.migrate_sqlite import migrate
        r1 = migrate(copy, db)
        self.assertGreater(r1["subscriptions"]["copied"], 0)
        self.assertGreater(r1["events"]["copied"], 0)
        r2 = migrate(copy, db)  # idempotent
        self.assertEqual(r2["events"]["copied"], 0)
        db.close()
        shutil.rmtree(tmp)


class Migrations(unittest.TestCase):
    def test_upgrade_is_idempotent_and_at_head(self):
        from agentline_bridge.db import current_revision
        from tests import _upgrade as upgrade       # the real one, not the copy other tests start from
        cfg = make_config(tempfile.mkdtemp())
        db = Database(cfg.db_url, migrate=False)
        upgrade(db.engine)
        upgrade(db.engine)
        self.assertEqual(current_revision(db.engine), "0029")
        db.close()
