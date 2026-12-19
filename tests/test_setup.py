"""Guided setup (v0.28.0): scripted answers, a fake AgentLine, two throwaway SQLite gateways."""
import os
import re
import tempfile
import unittest
from unittest import mock

import pyotp
from cryptography.fernet import Fernet

from agentline_bridge import agentline_admin as AA, auth, settings as S, setup_wizard as W
from agentline_bridge.config import Config
from agentline_bridge.db import Database


class Script(W.IO):
    """Answers questions in order; records everything said."""

    def __init__(self, answers):
        self.answers, self.out = list(answers), []

    def say(self, text=""):
        self.out.append(text)

    def _next(self, prompt):
        if not self.answers:
            raise AssertionError(f"no answer left for: {prompt}")
        self.out.append("? " + prompt)
        return self.answers.pop(0)

    def ask(self, prompt, default=None):
        v = self._next(prompt)
        return v if v != "" else (default or "")

    def secret(self, prompt):
        return self._next(prompt)

    def yes(self, prompt, default=True):
        v = self._next(prompt)
        return default if v == "" else v.lower().startswith("y")

    def text(self):
        return "\n".join(self.out)


class FakeAgentLine:
    def __init__(self, balance=10.0, trial=False, plan=None):
        self.bal = {"balance": balance, "rates": {"number_provision": 3.0},
                    "affordable": {"phone_numbers": int(balance // 3)},
                    "trial": {"status": "active"} if trial else {"status": "expired"}, "plan": plan}
        self.agents, self.numbers, self.calls, self.no_numbers_in = [], [], [], {"210"}
        self.webhook = {}

    def __call__(self, vals, method, path, body=None):
        self.calls.append((method, path, body))
        if vals.get("BRIDGE_AGENTLINE_API_KEY") != "al_good":
            return 401, {"detail": "invalid API key"}
        if path == "/v1/billing/balance":
            return 200, self.bal
        if path == "/v1/agents" and method == "GET":
            return 200, self.agents
        if path == "/v1/agents" and method == "POST":
            a = {"id": f"agt_new{len(self.agents) + 1}", "name": body["name"]}
            self.agents.append(a)
            return 200, a
        if path == "/v1/numbers" and method == "GET":
            return 200, self.numbers
        if path == "/v1/numbers" and method == "POST":
            if body["area_code"] in self.no_numbers_in:
                return 400, {"detail": "No number is available in that area code"}
            n = {"id": "num_1", "agent_id": body["agent_id"], "phone_number": f"+1{body['area_code']}2659822",
                 "status": "active"}
            self.numbers.append(n)
            return 200, n
        if path.startswith("/v1/webhooks"):
            return 200, self.webhook
        return 404, {"detail": "not found"}


def make_gateway(tmp, name, **extra):
    os.makedirs(os.path.join(tmp, name))
    env = os.path.join(tmp, name, "bridge.env")
    lines = {"BRIDGE_DB_PATH": os.path.join(tmp, name, "bridge.db"), "BRIDGE_DATABASE_URL": "",
             "BRIDGE_SECRET_KEY": "k" * 48, "BRIDGE_DATA_KEY": Fernet.generate_key().decode(),
             "BRIDGE_PUBLIC_BASE_URL": f"https://{name}.example.com", "BRIDGE_COOKIE_SECURE": "false", **extra}
    with open(env, "w") as fh:
        fh.write("\n".join(f"{k}={v}" for k, v in lines.items()) + "\n")
    cfg = Config.load(env)
    return env, cfg, Database(cfg.db_url)


class SetupBase(unittest.TestCase):
    def setUp(self):
        self.tmpd = tempfile.TemporaryDirectory()
        self.tmp = self.tmpd.name
        self.env, self.cfg, self.db = make_gateway(self.tmp, "julian")
        self.al = FakeAgentLine()
        p = mock.patch.object(AA, "_api", self.al)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmpd.cleanup)

    def env_vals(self):
        return AA.read_env(self.env)


class Pieces(SetupBase):
    def test_funds_check(self):
        self.assertEqual(W.funds_for_number({"balance": 0, "affordable": {"phone_numbers": 0},
                                             "trial": {"status": "active"}})[0], False)
        ok, words = W.funds_for_number({"balance": 7.0, "affordable": {"phone_numbers": 2},
                                        "rates": {"number_provision": 3.0}})
        self.assertTrue(ok)
        self.assertIn("$7.00", words)
        self.assertTrue(W.funds_for_number({"balance": 0, "plan": {"name": "Individual", "allowance": {}}})[0])

    def test_what_is_copied(self):
        for name in ("call_routing", "quiet_start", "outgoing_calls_enabled", "callback_host_allowlist"):
            self.assertTrue(W.copyable(name), name)
        for name in ("owner_name", "voice_name", "timezone", "smtp_host", "smtp_password", "agentline_api_key",
                     "public_base_url", "call_email_to", "private_hold", "private_block", "scheduling_rules"):
            self.assertFalse(W.copyable(name), name)
        for s in S.SETTINGS:  # nothing marked private is ever copied to another owner's gateway
            if getattr(s, "private", False):
                self.assertFalse(W.copyable(s.name), s.name)

    def test_copy_from_another_gateway_reencrypts_the_smtp_password(self):
        src_env, scfg, sdb = make_gateway(self.tmp, "dante")
        for name, raw in (("owner_name", "John"), ("call_routing", "both"), ("quiet_start", "22:00"),
                          ("smtp_host", "mail.example.net"), ("smtp_from_name", "Dante Gateway")):
            S.put(scfg, sdb, name, S.parse(S.BY_NAME[name], raw), "test")
        S.put(scfg, sdb, "smtp_password", "hunter2-long", "test")
        S.put(scfg, sdb, "private_block", S.parse(S.BY_NAME["private_block"], "123 Main St | home address"), "test")
        S.put(scfg, sdb, "scheduling_rules", S.parse(S.BY_NAME["scheduling_rules"], "Weekdays after 5pm"), "test")
        done = W.copy_settings(src_env, self.cfg, self.db, general=True, smtp=True)
        self.assertIn("call_routing", done)
        self.assertIn("smtp_password", done)
        self.assertNotIn("owner_name", done)
        self.assertNotIn("smtp_from_name", done)
        self.assertNotIn("private_block", done)
        self.assertNotIn("scheduling_rules", done)
        self.assertIsNone(self.db.one("SELECT value FROM settings WHERE name IN ('private_block','scheduling_rules')"))
        cfg2 = Config.load(self.env)
        S.refresh(cfg2, self.db, force=True)
        self.assertEqual((cfg2.call_routing, cfg2.smtp_host, cfg2.smtp_password), ("both", "mail.example.net",
                                                                                     "hunter2-long"))
        stored = self.db.one("SELECT value FROM settings WHERE name='smtp_password'")["value"]
        self.assertNotIn("hunter2", stored)
        self.assertEqual(auth.decrypt(cfg2, stored), "hunter2-long")  # our key, not the other gateway's

    def test_names_step(self):
        io = Script(["Charles", "Charles McCain", "Julian", "Jude", "Mars/Olympus", "America/Chicago"])
        W.step_names(io, self.cfg, self.db)
        self.assertEqual((self.cfg.owner_name, self.cfg.owner_full_name, self.cfg.assistant_name,
                          self.cfg.voice_name, self.cfg.timezone),
                         ("Charles", "Charles McCain", "Julian", "Jude", "America/Chicago"))
        self.assertIn("Not a known time zone", io.text())

    def test_admin_step_creates_login_and_checks_the_code(self):
        captured = {}
        real = auth.create_user

        def create(cfg, db, name, pw):
            captured["uri"] = real(cfg, db, name, pw)
            return captured["uri"]

        class CodeIO(Script):
            def ask(s, prompt, default=None):
                if "6-digit" in prompt:
                    secret = re.search(r"secret=([A-Z2-7]+)", captured["uri"]).group(1)
                    s.out.append("? " + prompt)
                    return pyotp.TOTP(secret).now()
                return super().ask(prompt, default)

        io = CodeIO(["charles", "short", "correct horse battery", "correct horse battery"])
        with mock.patch.object(auth, "create_user", create), mock.patch("agentline_bridge.__main__._print_totp"):
            self.assertEqual(W.step_admin(io, self.cfg, self.db, "charles@example.com"), "charles")
        row = self.db.one("SELECT username, email FROM admin_users")
        self.assertEqual((row["username"], row["email"]), ("charles", "charles@example.com"))
        self.assertIn("Authenticator confirmed", io.text())
        self.assertIn("At least 12 characters", io.text())
        # Run again: the login exists, nothing is asked.
        self.assertEqual(W.step_admin(Script([]), self.cfg, self.db, "charles@example.com"), "charles")


class AgentLineStep(SetupBase):
    def test_trial_only_pauses_after_the_agent_then_resumes_and_buys(self):
        S.put(self.cfg, self.db, "voice_name", "Jude", "test")
        self.al.bal = {"balance": 0.0, "affordable": {"phone_numbers": 0}, "trial": {"status": "active"},
                       "rates": {"number_provision": 3.0}}
        io = Script(["al_bad", "al_good"])
        with self.assertRaises(W.Paused):
            W.step_agentline(io, self.env)
        vals = self.env_vals()
        self.assertEqual(vals["BRIDGE_AGENTLINE_API_KEY"], "al_good")
        self.assertEqual(vals["BRIDGE_AGENTLINE_AGENT_ID"], "agt_new1")
        self.assertEqual(self.al.agents[0]["name"], "Jude")
        self.assertIn("free trial can't buy a number", io.text())
        self.assertIn("didn't accept the key", io.text())
        self.assertNotIn("al_good", io.text())  # the key is never echoed
        self.assertFalse([c for c in self.al.calls if c[:2] == ("POST", "/v1/numbers")])

        # Money added; run again: keeps the key and agent, 210 has none, 726 works.
        self.al.bal = {"balance": 10.0, "affordable": {"phone_numbers": 3}, "trial": {"status": "expired"},
                       "rates": {"number_provision": 3.0}}
        io = Script(["", "210", "y", "21", "726", "y"])
        vals = W.step_agentline(io, self.env)
        self.assertEqual(vals["BRIDGE_AGENTLINE_NUMBER"], "+17262659822")
        self.assertEqual(vals["BRIDGE_CALLBACK_HOST_ALLOWLIST"], W.DEFAULT_ALLOWLIST)
        self.assertEqual(len(self.al.agents), 1)  # no second agent
        self.assertIn("No luck with 210", io.text())
        self.assertIn("Three digits", io.text())

        # Third run: everything there, nothing bought.
        io = Script([""])
        W.step_agentline(io, self.env)
        self.assertEqual(len([c for c in self.al.calls if c[:2] == ("POST", "/v1/numbers")]), 2)
        self.assertIn("The agent's number: +17262659822", io.text())

    def test_existing_agent_can_be_chosen(self):
        self.al.agents = [{"id": "agt_old", "name": "Jude"}]
        self.al.numbers = [{"id": "n1", "agent_id": "agt_old", "phone_number": "+12105550123", "status": "active"}]
        vals = W.step_agentline(Script(["al_good", "1"]), self.env)
        self.assertEqual((vals["BRIDGE_AGENTLINE_AGENT_ID"], vals["BRIDGE_AGENTLINE_NUMBER"]),
                         ("agt_old", "+12105550123"))
        self.assertFalse([c for c in self.al.calls if c[0] == "POST"])

    def test_buying_can_be_declined(self):
        io = Script(["al_good", "n", "726", "n", ""])
        self.al.agents = []
        with self.assertRaises(W.Paused):
            W.step_agentline(io, self.env)
        self.assertFalse([c for c in self.al.calls if c[:2] == ("POST", "/v1/numbers")])


class Whole(SetupBase):
    def test_next_steps_and_root_check(self):
        AA.update_env(self.env, {"BRIDGE_AGENTLINE_NUMBER": "+17262659822"})
        S.put(self.cfg, self.db, "assistant_name", "Julian", "test")
        text = W.next_steps(self.env, "julian-gateway", "charles")
        for want in ("https://julian.example.com/mcp", "OAuth", "sms.received, call.question",
                     "get_scheduling_rules", "+1 726-265-9822", "deploy/setup.sh --instance julian-gateway",
                     "web filter"):
            self.assertIn(want, text)
        self.assertNotIn("JLSAdmin", text)
        with mock.patch.object(os, "geteuid", return_value=1000):
            io = Script([])
            self.assertEqual(W.run(self.env, "julian-gateway", io), 1)

    def test_next_steps_by_email(self):
        from agentline_bridge import mailer
        sent = []
        with mock.patch.object(mailer, "send_message", lambda cfg, to, subj, body: sent.append((to, subj, body))):
            io = Script([])
            self.assertFalse(W.offer_email(io, self.env, "o@example.com", "STEPS"))  # no email server yet
            self.assertIn("only on screen", io.text())
            for name, raw in (("smtp_host", "mail.example.net"), ("smtp_from", "gw@example.com"),
                              ("assistant_name", "Julian"), ("owner_name", "Charles")):
                S.put(self.cfg, self.db, name, S.parse(S.BY_NAME[name], raw), "test")
            self.assertFalse(W.offer_email(Script(["n"]), self.env, "o@example.com", "STEPS"))
            self.assertEqual(sent, [])
            io = Script([""])
            self.assertTrue(W.offer_email(io, self.env, "o@example.com", "STEPS"))
            to, subj, body = sent[0]
            self.assertEqual(to, "o@example.com")
            self.assertIn("next steps", subj)
            self.assertIn("Julian's instructions", body)
            self.assertTrue(body.endswith("STEPS"))
            self.assertIn("Sent to o@example.com", io.text())

        def boom(*a):
            raise OSError("refused")
        with mock.patch.object(mailer, "send_message", boom):
            io = Script([""])
            self.assertFalse(W.offer_email(io, self.env, "o@example.com", "STEPS"))
            self.assertIn("couldn't be sent (OSError)", io.text())

    def test_cli_has_setup(self):
        from agentline_bridge import __main__ as M
        with mock.patch.object(W, "run", return_value=0) as r:
            self.assertEqual(M.main(["--env-file", self.env, "setup", "--instance", "julian-gateway"]), 0)
        r.assert_called_once_with(self.env, "julian-gateway")
