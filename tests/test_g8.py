"""G8: backups (dump, restore, schedule, pruning) and alerts."""

import datetime as dt
import os
import tempfile
import time
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from agentline_bridge import alerts as A, backup as B, billing, contacts as C, settings as S
from agentline_bridge.config import Config
from agentline_bridge.db import Database, sqlite_url
from tests.helpers import make_config, reset_database


class G8Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(self.tmp.name, smtp_host="smtp.example.com", smtp_from="gw@example.com",
                               call_email_to="john@example.com", agentline_api_key="al_test")
        self.db = Database(self.cfg.db_url)
        if self.cfg.database_url:
            reset_database(self.db)
        billing._cache.clear()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def mails(self, like="%"):
        return self.db.query("SELECT subject, body FROM email_outbox WHERE subject LIKE ? ORDER BY id", (like,))


class Backups(G8Base):
    def seed(self):
        C.create(self.db, {"name": "Ann", "phones": ["+15045550120"], "user_notes": "café ☕"}, "admin:john")
        now = int(time.time())
        self.db.execute("INSERT INTO deliveries(event_id, subscription_id, body, status, attempts, next_attempt_at, "
                        "created_at) VALUES (?,?,?,?,?,?,?)", ("evt_1", "sub_1", b"\x00\xffbinary", "delivered",
                                                               1, now, now))
        S.put(self.cfg, self.db, "backup_hour", 5, "test")

    def test_round_trip(self):
        self.seed()
        path = os.path.join(self.tmp.name, "b.json.gz")
        info = B.dump(self.db, path)
        self.assertGreater(info["rows"], 3)
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        other = Database(sqlite_url(os.path.join(self.tmp.name, "restored.db")))
        r = B.restore(other, path)
        self.assertEqual(r["rows"], info["rows"])
        self.assertEqual(other.one("SELECT user_notes FROM contacts")["user_notes"], "café ☕")
        self.assertEqual(bytes(other.one("SELECT body FROM deliveries")["body"]), b"\x00\xffbinary")
        self.assertEqual(other.one("SELECT value FROM settings WHERE name='backup_hour'")["value"], "5")
        with self.assertRaises(B.BackupError):  # not a fresh database any more
            B.restore(other, path)
        self.assertEqual(B.restore(other, path, force=True)["rows"], info["rows"])  # --force replaces
        other.close()

    def test_refuses_other_revision_and_junk(self):
        self.seed()
        path = os.path.join(self.tmp.name, "b.json.gz")
        B.dump(self.db, path)
        doc = B.read(path)
        doc["revision"] = "0001"
        import gzip
        import json
        with gzip.open(path, "wt") as f:
            json.dump(doc, f)
        other = Database(sqlite_url(os.path.join(self.tmp.name, "r2.db")))
        with self.assertRaises(B.BackupError):
            B.restore(other, path)
        junk = os.path.join(self.tmp.name, "junk.json.gz")
        with gzip.open(junk, "wt") as f:
            f.write("{}")
        with self.assertRaises(B.BackupError):
            B.restore(other, junk)
        other.close()

    def test_schedule_and_prune(self):
        tz = ZoneInfo(self.cfg.timezone or "UTC")
        sched = B.BackupScheduler(self.cfg, self.db)
        early = dt.datetime(2026, 12, 12, 2, 30, tzinfo=tz).timestamp()
        self.assertIsNone(sched.run_once(early))  # before 3:00
        self.assertEqual(sched.run_once(early + 3600), "written")
        sched.next_check = 0
        self.assertIsNone(sched.run_once(early + 7200))  # once a day
        d = B.backup_dir(self.cfg)
        for day in range(1, 21):  # 20 old backups
            p = os.path.join(d, f"backup-202611{day:02d}-030000.json.gz")
            open(p, "w").close()
            old = dt.datetime(2026, 11, day, 3, tzinfo=tz).timestamp()
            os.utime(p, (old, old))
        sched.prune(early + 3600)
        left = [b["name"] for b in B.list_backups(self.cfg)]
        self.assertEqual(len(left), 3)  # today's + the 2 newest old ones (14-day window, 3 always kept)
        self.assertTrue(left[0].startswith("backup-20261212"))

    def test_failure_raises_alert(self):
        sched = B.BackupScheduler(self.cfg, self.db)
        with mock.patch.object(B, "dump", side_effect=OSError("disk full")):
            self.assertEqual(sched.run_once(dt.datetime(2026, 12, 12, 4, tzinfo=ZoneInfo(self.cfg.timezone or "UTC"))
                                            .timestamp()), "failed")
        chk = A.AlertChecker(self.cfg, self.db, sched)
        chk.backup(time.time())
        self.assertEqual([a["akey"] for a in A.active(self.db)], ["backup_failed"])
        self.assertIn("disk full", self.mails("%ALERT%")[0]["body"])


class Alerts(G8Base):
    def test_raise_repeat_resolve(self):
        self.assertTrue(A.raise_alert(self.db, self.cfg, "texts_failing", "2 texts failed"))
        self.assertFalse(A.raise_alert(self.db, self.cfg, "texts_failing", "3 texts failed"))  # within 24 h
        self.assertEqual(len(self.mails("%ALERT%")), 1)
        self.assertEqual(A.active(self.db)[0]["detail"], "3 texts failed")
        self.assertTrue(A.resolve(self.db, self.cfg, "texts_failing"))
        self.assertEqual(len(self.mails("%Resolved%")), 1)
        self.assertEqual(A.active(self.db), [])
        self.assertFalse(A.resolve(self.db, self.cfg, "texts_failing"))

    def test_disabled_records_but_doesnt_email(self):
        S.put(self.cfg, self.db, "alerts_enabled", False, "test")
        A.raise_alert(self.db, self.cfg, "texts_failing", "x")
        self.assertEqual(len(A.active(self.db)), 1)
        self.assertEqual(self.mails(), [])

    def test_outgoing_subscription(self):
        chk = A.AlertChecker(self.cfg, self.db)
        now = time.time()
        sub = lambda sid, name, exp, status="active": self.db.execute(
            "INSERT INTO subscriptions(id, principal, name, arguments_json, url, secret, created_at, refreshed_at, "
            "expires_at, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sid, "p", name, "{}", "https://chatgpt.com/x", "k", int(now), int(now), int(exp), status))
        sub("t1", "sms.received", now + 86400)
        keys = lambda: [a["akey"] for a in A.active(self.db)]
        # Never used outgoing calls: no alert.
        chk.subscription(now)
        chk.subscription(now + 31 * 60)
        self.assertEqual(keys(), [])
        # Had one that lapsed: alert only after the grace period.
        sub("o1", "call.outgoing", now - 60, "expired")
        chk.subscription(now + 32 * 60)
        self.assertEqual(keys(), [])
        chk.subscription(now + 63 * 60)
        self.assertEqual(keys(), ["no_outgoing_subscription"])
        self.assertIn("call.outgoing", A.active(self.db)[0]["detail"])
        # Subscribed again: resolved.
        sub("o2", "call.outgoing", now + 86400)
        chk.subscription(now + 64 * 60)
        self.assertEqual(keys(), [])

    def test_default_lease_is_30_days(self):
        self.assertEqual(Config(db_path="x").subscription_default_ttl_s, 30 * 86400)

    def test_checks(self):
        chk = A.AlertChecker(self.cfg, self.db)
        now = time.time()
        # No subscription: only after the grace period.
        chk.subscription(now)
        self.assertEqual(A.active(self.db), [])
        chk.subscription(now + 31 * 60)
        self.assertEqual([a["akey"] for a in A.active(self.db)], ["no_subscription"])
        self.db.execute("INSERT INTO subscriptions(id, principal, name, arguments_json, url, secret, created_at, "
                        "refreshed_at, expires_at, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        ("s1", "p", "sms.received", "{}", "https://chatgpt.com/x", "k", int(now), int(now),
                         int(now) + 3600, "active"))
        chk.subscription(now + 32 * 60)
        self.assertEqual(A.active(self.db), [])
        # Failed texts, not counting opt-outs (409).
        for status, code in (("failed", 409), ("failed", 403)):
            self.db.execute("INSERT INTO sms_outbox(dedup_key, kind, to_number, body, status, attempts, next_attempt_at, "
                            "created_at, http_status) VALUES (?,?,?,?,?,?,?,?,?)",
                            (f"k{code}", "dante", "+15045550120", "x", status, 1, int(now), int(now), code))
        chk.texts(now)
        self.assertIn("1 text(s)", A.active(self.db)[0]["detail"])
        # Bad signatures over the threshold.
        for _ in range(5):
            self.db.execute("INSERT INTO webhook_receipts(received_at, signature_ok, outcome) VALUES (?,?,?)",
                            (int(now), 0, "rejected_signature"))
        chk.signatures(now)
        self.assertIn("bad_signatures", [a["akey"] for a in A.active(self.db)])
        # Stuck deliveries.
        self.db.execute("INSERT INTO deliveries(event_id, subscription_id, body, status, attempts, next_attempt_at, "
                        "created_at) VALUES (?,?,?,?,?,?,?)", ("e", "s1", b"{}", "pending", 4, int(now), int(now) - 3600))
        chk.deliveries(now)
        self.assertIn("deliveries_failing", [a["akey"] for a in A.active(self.db)])

    def test_balance_low(self):
        chk = A.AlertChecker(self.cfg, self.db)
        from agentline_bridge import history
        with mock.patch.object(history, "agentline_get", lambda cfg, path, params=None: {"balance": 1.25}):
            chk.balance(time.time())
        self.assertIn("$1.25", A.active(self.db)[0]["detail"])
        billing._cache.clear()
        with mock.patch.object(history, "agentline_get", side_effect=history.HistoryError("down")):
            chk.balance(time.time())  # unknown: the alert stays as it was
        self.assertEqual(len(A.active(self.db)), 1)

    def test_web_down_after_three_failures(self):
        chk = A.AlertChecker(self.cfg, self.db)
        self.cfg.bind_port = 1  # nothing listens there
        for _ in range(2):
            chk.web(time.time())
        self.assertEqual(A.active(self.db), [])
        chk.web(time.time())
        self.assertEqual([a["akey"] for a in A.active(self.db)], ["web_down"])

    def test_direct_send_for_worker_down(self):
        with mock.patch("agentline_bridge.mailer.send_message") as send:
            A.raise_alert(self.db, self.cfg, "worker_down", "stopped", direct=True)
            A.resolve(self.db, self.cfg, "worker_down", direct=True)
        self.assertEqual([c.args[2] for c in send.call_args_list],
                         ["[Dante Gateway] ALERT: The delivery worker has stopped",
                          "[Dante Gateway] Resolved: The delivery worker has stopped"])
        self.assertEqual(self.mails(), [])  # not through the outbox: the worker sends that


class DrillSafety(G8Base):
    def test_drill_neutralizes_copy(self):
        now = int(time.time())
        self.db.execute("INSERT INTO subscriptions(id, principal, name, arguments_json, url, secret, created_at, "
                        "refreshed_at, expires_at, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        ("s1", "p", "sms.received", "{}", "https://chatgpt.com/x", "k", now, now, now + 3600, "active"))
        self.db.execute("INSERT INTO sms_outbox(dedup_key, kind, to_number, body, status, attempts, next_attempt_at, "
                        "created_at) VALUES (?,?,?,?,?,?,?,?)", ("k1", "dante", "+15045550120", "x", "pending", 0, now, now))
        S.put(self.cfg, self.db, "smtp_host", "mail.example.com", "test")
        path = os.path.join(self.tmp.name, "b.json.gz")
        B.dump(self.db, path)
        other = Database(sqlite_url(os.path.join(self.tmp.name, "drill.db")))
        cfg2 = make_config(self.tmp.name, db_path=os.path.join(self.tmp.name, "drill.db"))
        B.restore(other, path)
        B.neutralize(other, cfg2)
        S.refresh(cfg2, other, force=True)
        self.assertEqual((cfg2.smtp_host, cfg2.alerts_enabled), ("", False))
        self.assertEqual(other.one("SELECT status FROM subscriptions")["status"], "cancelled")
        self.assertEqual(other.one("SELECT status FROM sms_outbox")["status"], "failed")
        other.close()

    def test_no_login_without_password(self):
        from agentline_bridge.mailer import Mailer
        self.cfg.smtp_user, self.cfg.smtp_password = "smtp@example.com", ""
        self.assertFalse(self.cfg.smtp_configured)
        self.db.execute("INSERT INTO email_outbox(dedup_key, kind, to_addr, subject, body, status, attempts, "
                        "next_attempt_at, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        ("e1", "test", "john@example.com", "s", "b", "pending", 0, 0, 0))
        sender = mock.Mock()
        self.assertEqual(Mailer(self.cfg, self.db, sender=sender).run_once(), 0)
        sender.assert_not_called()  # never tries to log in with a missing password


class Cli(unittest.TestCase):
    def test_cli_starts(self):
        """Every service start runs the CLI (init-db): it must at least start (v0.12.0 crashed here)."""
        import subprocess
        import sys
        env = dict(os.environ, BRIDGE_ENV_FILE="/nonexistent")
        for args in (["--help"], ["gen-secret"]):
            r = subprocess.run([sys.executable, "-m", "agentline_bridge", *args], capture_output=True, text=True,
                               env=env, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))), timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])


class BackupFolder(unittest.TestCase):
    def test_env_sets_folder(self):
        with tempfile.TemporaryDirectory() as d:
            envf = os.path.join(d, "bridge.env")
            open(envf, "w").write(f"BRIDGE_DB_PATH={d}/x/bridge.db\nBRIDGE_BACKUP_DIR=/var/www/site/backups/gw\n")
            cfg = Config.load(envf)
            self.assertEqual(B.backup_dir(cfg), "/var/www/site/backups/gw")
            open(envf, "w").write(f"BRIDGE_DB_PATH={d}/x/bridge.db\n")
            self.assertEqual(B.backup_dir(Config.load(envf)), os.path.join(d, "x", "backups"))
