"""Guided setup (v0.28.0): everything after the server pieces, in the order a new owner needs it.

Run by deploy/install.sh (or deploy/setup.sh to resume) as root:
    python -m agentline_bridge --env-file /etc/NAME/bridge.env setup --instance NAME

Steps, each skipped when it is already done, so the setup can simply be run again (for example after adding
money at AgentLine):
  1. names and time zone          5. AgentLine: API key, funds check, agent, phone number (asks before buying)
  2. copy settings from another   6. webhook: set, signed test, call wake off
     gateway on this server       7. the phone greeting (built-in script with the new names)
  3. email (SMTP), account email  8. what to do next (ChatGPT, a test text), also saved to setup-summary.txt
                                     and, if email is set up, emailed to the owner (asks first)
  4. admin login with QR code

Learned from the second install (2026-12-18): the API key had nowhere to go, the agent and number can only be
made once the key is in, the free trial can't buy a number, and copying settings by hand was error-prone.
Nothing secret is printed or written to the summary.
"""

from __future__ import annotations

import getpass
import glob
import json
import os
import re
import sys
import time
from argparse import Namespace
from zoneinfo import ZoneInfo, available_timezones

from . import agentline_admin as AA
from .config import Config
from .db import Database

DEFAULT_ALLOWLIST = "openai.com,chatgpt.com"
DASHBOARD = "https://agentline.cloud/dashboard"
IDENTITY = ("owner_name", "owner_full_name", "assistant_name", "voice_name", "timezone")


class Paused(Exception):
    """Stop here; running the setup again carries on from this step."""


class IO:
    """Terminal prompts (replaced in tests)."""

    def say(self, text: str = "") -> None:
        print(text, flush=True)

    def ask(self, prompt: str, default: str | None = None) -> str:
        shown = f"{prompt} [{default}]: " if default else f"{prompt}: "
        v = input(shown).strip()
        return v or (default or "")

    def secret(self, prompt: str) -> str:
        return getpass.getpass(prompt + ": ").strip()

    def yes(self, prompt: str, default: bool = True) -> bool:
        while True:
            v = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
            if not v:
                return default
            if v in ("y", "yes", "n", "no"):
                return v.startswith("y")


def heading(io: IO, n: int, title: str) -> None:
    io.say()
    io.say(f"--- Step {n} of 8: {title} " + "-" * max(3, 50 - len(title)))


# --- helpers ------------------------------------------------------------------------------------------------

def _load(env_file: str) -> tuple[Config, Database]:
    from . import settings as S
    cfg = Config.load(env_file)
    db = Database(cfg.db_url)
    S.refresh(cfg, db, force=True)
    return cfg, db


def _env(env_file: str) -> dict:
    return AA.read_env(env_file)


def _put(cfg, db, name: str, raw: str) -> None:
    from . import settings as S
    S.put(cfg, db, name, S.parse(S.BY_NAME[name], raw), "setup")


def _ask_valid(io: IO, cfg, db, name: str, prompt: str, default: str | None) -> None:
    from . import settings as S
    while True:
        raw = io.ask(prompt, default)
        try:
            S.put(cfg, db, name, S.parse(S.BY_NAME[name], raw), "setup")
            return
        except S.SettingError as e:
            io.say(f"  {e}")


def _items(body) -> list:
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for k in ("data", "items", "agents", "numbers"):
            if isinstance(body.get(k), list):
                return body[k]
    return []


def _err(body) -> str:
    if isinstance(body, dict):
        d = body.get("detail") or body.get("error") or body.get("message") or body
        if isinstance(d, dict):
            d = d.get("message") or d.get("detail") or json.dumps(d)
        return str(d)[:300]
    return str(body)[:300]


def other_gateways(own_env: str) -> list[dict]:
    """Other gateway copies on this server: /etc/*/bridge.env with a database."""
    out = []
    for path in sorted(glob.glob("/etc/*/bridge.env")):
        if os.path.realpath(path) == os.path.realpath(own_env):
            continue
        try:
            vals = AA.read_env(path)
        except OSError:
            continue
        if vals.get("BRIDGE_DATABASE_URL") or vals.get("BRIDGE_DB_PATH"):
            out.append({"instance": os.path.basename(os.path.dirname(path)), "env": path,
                        "site": vals.get("BRIDGE_PUBLIC_BASE_URL", "")})
    return out


def copyable(name: str) -> bool:
    """General settings worth copying: not names, addresses, private details, scheduling instructions, secrets,
    AgentLine or email-server details."""
    from . import settings as S
    s = S.BY_NAME.get(name)
    if not s or name in IDENTITY or name == "public_base_url" or getattr(s, "private", False):
        return False  # private: the owner's private details and scheduling instructions stay with that owner
    if name.startswith(("agentline_", "smtp_")) or name == "scheduling_open":
        return False  # letting anyone book is each owner's own choice
    return s.kind not in ("secret", "email", "recipient")


def copy_settings(src_env: str, cfg, db, general: bool, smtp: bool) -> list[str]:
    """Copy from another gateway; secrets are decrypted with its key and stored with ours. Returns names copied."""
    from . import settings as S
    from .auth import audit, decrypt
    scfg = Config.load(src_env)
    sdb = Database(scfg.db_url)
    rows = {r["name"]: r["value"] for r in sdb.query("SELECT name, value FROM settings")}
    done = []
    for name, stored in rows.items():
        s = S.BY_NAME.get(name)
        if not s:
            continue
        if general and copyable(name):
            S.put(cfg, db, name, S.parse(s, stored), "setup (copied)")
            done.append(name)
        elif smtp and name.startswith("smtp_") and name != "smtp_from_name":
            value = decrypt(scfg, stored) if s.kind == "secret" else S.parse(s, stored)
            S.put(cfg, db, name, value, "setup (copied)")
            done.append(name)
    audit(db, "setup", "setup.copied", {"from": os.path.basename(os.path.dirname(src_env)), "settings": sorted(done)})
    return done


# --- the steps ----------------------------------------------------------------------------------------------

def step_names(io: IO, cfg, db) -> None:
    from . import settings as S
    have = S.overrides(db)
    io.say("Who is this for, and what are the assistants called?")
    io.say("  The chat assistant lives in ChatGPT; the phone voice answers and makes calls at AgentLine.")
    _ask_valid(io, cfg, db, "owner_name", "  Owner's first name (as the assistants say it)",
               cfg.owner_name if "owner_name" in have else None)
    full_default = cfg.owner_full_name if "owner_full_name" in have and cfg.owner_full_name else None
    _ask_valid(io, cfg, db, "owner_full_name", "  Owner's full name (for 'X's office')", full_default)
    _ask_valid(io, cfg, db, "assistant_name", "  Chat assistant's name (ChatGPT)", cfg.assistant_name)
    _ask_valid(io, cfg, db, "voice_name", "  Phone voice's name (AgentLine)", cfg.voice_name)
    while True:
        tz = io.ask("  Time zone (e.g. America/Chicago, America/New_York, America/Los_Angeles)", cfg.timezone)
        if tz in available_timezones():
            _put(cfg, db, "timezone", tz)
            break
        io.say("  Not a known time zone name; use the Region/City form.")


def step_copy(io: IO, cfg, db, env_file: str) -> set[str]:
    others = other_gateways(env_file)
    if not others:
        io.say("No other gateway on this server; starting from the built-in settings.")
        return set()
    io.say("Other gateways on this server:")
    for i, g in enumerate(others, 1):
        io.say(f"  {i}) {g['instance']}  {g['site']}")
    if not io.yes("Copy settings from one of them? (never contacts, private details, scheduling rules or history)",
                  False):
        return set()
    pick = others[0]
    if len(others) > 1:
        while True:
            v = io.ask("  Which one (number)", "1")
            if v.isdigit() and 1 <= int(v) <= len(others):
                pick = others[int(v) - 1]
                break
    general = io.yes(f"  Copy {pick['instance']}'s general settings (call rules, quiet hours, limits, routing)?", True)
    smtp = io.yes(f"  Copy {pick['instance']}'s email server (SMTP) settings? (the From name is asked separately)", True)
    if not (general or smtp):
        return set()
    try:
        done = copy_settings(pick["env"], cfg, db, general, smtp)
    except Exception as e:  # a database we can't open: carry on without copying
        io.say(f"  Couldn't copy from {pick['instance']}: {type(e).__name__}. Carrying on with the built-in settings.")
        return set()
    io.say(f"  Copied {len(done)} settings from {pick['instance']}.")
    return set(done)


def step_email(io: IO, cfg, db) -> str:
    from . import settings as S
    have = S.overrides(db)
    if not cfg.smtp_host:
        io.say("Email lets the gateway send call messages, approvals and alerts. You can skip it and fill it in")
        io.say("later at Settings > Email (SMTP) in the admin panel.")
        host = io.ask("  SMTP server (blank to skip)", "")
        if host:
            _put(cfg, db, "smtp_host", host)
            _ask_valid(io, cfg, db, "smtp_port", "  Port", "587")
            _ask_valid(io, cfg, db, "smtp_security", "  Security: starttls, ssl or none", "starttls")
            user = io.ask("  Username (blank if none)", "")
            if user:
                _put(cfg, db, "smtp_user", user)
                pw = io.secret("  Password (not shown)")
                if pw:
                    S.put(cfg, db, "smtp_password", pw, "setup")
            _ask_valid(io, cfg, db, "smtp_from", "  From address (e.g. no-reply@yourdomain.com)", None)
    else:
        io.say(f"Email server: {cfg.smtp_host} (already set).")
    if cfg.smtp_host and "smtp_from_name" not in have:
        _ask_valid(io, cfg, db, "smtp_from_name", "  From name on the emails", "{assistant} Gateway")
    while True:
        addr = io.ask("  The owner's email address (account email: call messages, approvals and alerts go here)",
                      getattr(cfg, "account_email", "") or None)
        if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", addr or ""):
            return addr
        io.say("  That doesn't look like an email address.")


def step_admin(io: IO, cfg, db, email: str) -> str | None:
    from . import auth
    from .__main__ import _print_totp
    users = db.query("SELECT username FROM admin_users ORDER BY id")
    if users:
        name = users[0]["username"]
        io.say(f"Admin login '{name}' already exists; skipping. (deploy/admin.sh manages logins.)")
        try:
            auth.set_email(cfg, db, name, email)
        except Exception:
            pass
        return name
    io.say("The admin panel login. Have an authenticator app ready on the owner's phone")
    io.say("(Google Authenticator, Microsoft Authenticator, 1Password, Authy, ...).")
    while True:
        name = io.ask("  Login name (letters and numbers, e.g. a first name)", None)
        if re.fullmatch(r"[A-Za-z0-9._-]{2,64}", name or ""):
            break
        io.say("  Use 2 to 64 letters, numbers, dots, dashes or underscores.")
    while True:
        pw = io.secret("  Password (12+ characters, not shown)")
        if len(pw) < 12:
            io.say("  At least 12 characters, please.")
            continue
        if pw == io.secret("  Repeat the password"):
            break
        io.say("  The two didn't match; try again.")
    uri = auth.create_user(cfg, db, name, pw)
    del pw
    auth.set_email(cfg, db, name, email)
    _print_totp(uri)
    import pyotp
    from urllib.parse import parse_qs, urlsplit
    totp = pyotp.TOTP(parse_qs(urlsplit(uri).query)["secret"][0])
    for _ in range(5):
        code = io.ask("  Scan the code, then type the 6-digit number the app shows (blank to check later)", "")
        if not code:
            io.say("  OK. The first sign-in at /admin will confirm it.")
            break
        if totp.verify(code.replace(" ", ""), valid_window=1):
            io.say("  Authenticator confirmed.")
            break
        io.say("  That code didn't match. Check the phone's clock is right, and try the newest code.")
    return name


def step_owner_phone(io: IO, cfg, db) -> None:
    from . import contacts as C
    if db.one("SELECT id FROM contacts WHERE is_owner=1"):
        return
    io.say("The owner's own mobile number lets the gateway recognize the owner's texts and calls")
    io.say("(approvals by text, booking permission). Optional.")
    while True:
        raw = io.ask("  Owner's mobile number (blank to skip)", "")
        if not raw:
            return
        try:
            c = C.create(db, {"name": cfg.owner_full_name or cfg.owner_name, "phones": [raw]}, "admin:setup",
                         country_code=cfg.default_country_code)
            C.set_owner(db, c["id"], "admin:setup")
            io.say("  Saved as the owner contact.")
            return
        except C.ContactError as e:
            io.say(f"  {e}")


def _balance(vals: dict) -> dict:
    s, b = AA._api(vals, "GET", "/v1/billing/balance")
    if s != 200 or not isinstance(b, dict):
        raise Paused(f"AgentLine didn't accept the key ({s}: {_err(b)}).")
    return b


def funds_for_number(bal: dict) -> tuple[bool, str]:
    """(enough, words) for buying one number. The free trial can't buy one."""
    rate = (bal.get("rates") or {}).get("number_provision") or 3.0
    plan = bal.get("plan") if isinstance(bal.get("plan"), dict) else None
    if plan:
        left = ((plan.get("allowance") or {}).get("numbers_remaining"))
        if left is None or left > 0:
            return True, f"plan {plan.get('name') or ''} (includes numbers)".replace("  ", " ")
    money = bal.get("balance") or 0
    can = (bal.get("affordable") or {}).get("phone_numbers")
    enough = (can or 0) >= 1 if can is not None else money >= rate
    words = f"wallet ${money:.2f}; a number costs ${rate:.2f} every 30 days"
    return enough, words


def step_agentline(io: IO, env_file: str) -> dict:
    vals = _env(env_file)
    io.say("The phone side runs at AgentLine (https://agentline.cloud).")
    key = vals.get("BRIDGE_AGENTLINE_API_KEY", "")
    if key and io.yes("  Use the AgentLine API key already saved?", True):
        pass
    else:
        io.say("  Find the key in AgentLine's dashboard (" + DASHBOARD + "), under API keys.")
        while True:
            key = io.secret("  AgentLine API key (not shown)")
            if not key:
                raise Paused("No API key yet.")
            try:
                _balance({**vals, "BRIDGE_AGENTLINE_API_KEY": key})
                break
            except Paused as e:
                io.say("  " + str(e) + " Check the key and try again (blank to stop here).")
        AA.update_env(env_file, {"BRIDGE_AGENTLINE_API_KEY": key})
        vals = _env(env_file)
    bal = _balance(vals)
    trial = bal.get("trial") if isinstance(bal.get("trial"), dict) else {}
    io.say(f"  Key accepted. Balance: ${bal.get('balance') or 0:.2f}"
           + (" (free trial active)" if trial.get("status") == "active" else ""))

    # Agent
    s, body = AA._api(vals, "GET", "/v1/agents")
    agents = _items(body) if s == 200 else []
    agent_id = vals.get("BRIDGE_AGENTLINE_AGENT_ID", "")
    if agent_id and not any(a.get("id") == agent_id for a in agents):
        io.say(f"  The saved agent {agent_id} isn't on this AgentLine account; choosing again.")
        agent_id = ""
    cfg, db = _load(env_file)
    if not agent_id:
        choice = "n"
        if agents:
            io.say("  Agents already on this AgentLine account:")
            for i, a in enumerate(agents, 1):
                io.say(f"    {i}) {a.get('name')}  ({a.get('id')})")
            io.say("    n) create a new agent")
            while True:
                choice = io.ask("  Use which", "n").lower()
                if choice == "n" or (choice.isdigit() and 1 <= int(choice) <= len(agents)):
                    break
        if choice == "n":
            s, a = AA._api(vals, "POST", "/v1/agents", {"name": cfg.voice_name})
            if s >= 300 or not isinstance(a, dict) or not a.get("id"):
                raise Paused(f"AgentLine didn't create the agent ({s}: {_err(a)}).")
            agent_id = a["id"]
            io.say(f"  Created the agent '{cfg.voice_name}' ({agent_id}). Creating an agent is free.")
        else:
            agent_id = agents[int(choice) - 1]["id"]
        AA.update_env(env_file, {"BRIDGE_AGENTLINE_AGENT_ID": agent_id})
        vals = _env(env_file)

    # Number
    s, body = AA._api(vals, "GET", "/v1/numbers")
    mine = [n for n in (_items(body) if s == 200 else [])
            if n.get("agent_id") == agent_id and (n.get("status") or "active") == "active"]
    number = mine[0]["phone_number"] if mine else ""
    if not number:
        enough, words = funds_for_number(bal)
        if not enough:
            io.say()
            io.say("  The agent needs a phone number, and the account can't pay for one yet (" + words + ").")
            io.say("  The free trial can't buy a number. Add money (or choose a plan) at " + DASHBOARD + ",")
            io.say("  then run this setup again: it carries on from here.")
            raise Paused("Waiting for money on the AgentLine account.")
        io.say(f"  Now the phone number ({words}).")
        while True:
            area = io.ask("  Area code for the number (3 digits; blank to stop here)", "")
            if not area:
                raise Paused("No number bought yet.")
            if not re.fullmatch(r"\d{3}", area):
                io.say("  Three digits, e.g. 210.")
                continue
            if not io.yes(f"  Buy a {area} number now? This charges the AgentLine account.", True):
                continue
            s, n = AA._api(vals, "POST", "/v1/numbers", {"agent_id": agent_id, "country": "US",
                                                         "number_type": "local", "area_code": area})
            if s < 300 and isinstance(n, dict) and n.get("phone_number"):
                number = n["phone_number"]
                io.say(f"  Bought {number}.")
                break
            io.say(f"  No luck with {area} ({s}: {_err(n)}).")
            io.say("  Try a nearby area code, or try the same one again later.")
    else:
        io.say(f"  The agent's number: {number}.")
    updates = {"BRIDGE_AGENTLINE_NUMBER": number}
    if not vals.get("BRIDGE_CALLBACK_HOST_ALLOWLIST"):
        updates["BRIDGE_CALLBACK_HOST_ALLOWLIST"] = DEFAULT_ALLOWLIST
    AA.update_env(env_file, updates)
    return _env(env_file)


def step_webhook(io: IO, env_file: str, instance: str, wait_s: int = 20) -> bool:
    vals = _env(env_file)
    base = vals.get("BRIDGE_PUBLIC_BASE_URL", "").rstrip("/")
    io.say(f"AgentLine sends texts and calls to {base}/webhooks/agentline.")
    q = "?agent_id=" + vals["BRIDGE_AGENTLINE_AGENT_ID"]
    s, cur = AA._api(vals, "GET", "/v1/webhooks" + q)
    if isinstance(cur, list):
        cur = cur[0] if cur else {}
    current_url = (cur.get("url") if isinstance(cur, dict) and s == 200 else "") or ""
    ready = (vals.get("BRIDGE_AGENTLINE_WEBHOOK_ENABLED") == "true" and vals.get("BRIDGE_AGENTLINE_WEBHOOK_SECRET")
             and current_url.rstrip("/") == base + "/webhooks/agentline")
    if not ready:
        if current_url and current_url.rstrip("/") != base + "/webhooks/agentline":
            io.say(f"  This agent's webhook points somewhere else ({current_url}).")
            if not io.yes("  Point it at this gateway instead?", True):
                raise Paused("Webhook left as it was.")
        if AA.run(Namespace(action="set", confirm=True, service=instance), env_file) != 0:
            raise Paused("AgentLine didn't accept the webhook.")
        AA.run(Namespace(action="call-wake", value="off", confirm=True, service=instance), env_file)
        time.sleep(3)  # the web process restarted with the new secret
    cfg, db = _load(env_file)
    since = int(time.time()) - 1
    AA.run(Namespace(action="test", confirm=False, service=instance), env_file)
    for _ in range(wait_s):
        r = db.one("SELECT signature_ok FROM webhook_receipts WHERE received_at>=? ORDER BY id DESC", (since,))
        if r:
            if r["signature_ok"]:
                io.say("  Test event received and its signature checked. AgentLine can reach the gateway.")
                return True
            io.say("  A test event arrived but its signature didn't match. Run the setup again.")
            return False
        time.sleep(1)
    io.say("  No test event arrived. Check the site loads over HTTPS and that the website is connected to the")
    io.say("  gateway (install.sh --apache), then run the setup again.")
    return False


def step_greeting(io: IO, env_file: str) -> None:
    from . import call_scripts as CS
    cfg, db = _load(env_file)
    if CS.current(db):
        io.say("The phone script is already published; change it at Settings > Incoming call script.")
        return
    values = dict(CS.DEFAULT)
    preview = CS.filled(cfg, values)["initial_greeting"]
    io.say(f"Callers will hear: \"{preview}\"")
    io.say("  (The full script and greeting can be changed later at Settings > Incoming call script.)")
    try:
        CS.publish(db, cfg, values, "built-in script, published by the installer", "setup", source="setup")
        io.say("  Published to the phone voice.")
    except CS.ScriptError as e:
        io.say(f"  Not published ({e}); publish it from the admin panel later.")


def next_steps(env_file: str, instance: str, login: str | None) -> str:
    cfg, db = _load(env_file)
    from .contacts import format_phone
    base = cfg.public_base_url.rstrip("/")
    owner, assistant = cfg.owner_name, cfg.assistant_name
    number = format_phone(cfg.agentline_number) if cfg.agentline_number else "(no number yet)"
    return f"""
What to do next
===============
1. Sign in to the admin panel: {base}/admin  (login: {login or 'see deploy/admin.sh list'}, password and
   the authenticator code). Look over Settings; every option is there.

2. Connect ChatGPT, so {assistant} can use the gateway. In ChatGPT's settings, under connectors or apps,
   add a custom connector:
       URL:            {base}/mcp
       Authentication: OAuth (sign in with the admin login when ChatGPT asks)
   Then, in a chat, ask {assistant} to subscribe to these events: sms.received, call.question,
   call.completed and call.outgoing. Approve each one when ChatGPT asks.

3. Add these lines to {assistant}'s instructions in ChatGPT (or your own wording):
   - "Texts and calls go through the {cfg.app_name or 'gateway'} connector. Before offering
     appointment times to anyone, call get_scheduling_rules and follow what it says. When a text or
     call says booking.bookingOnly, help that person only with booking an appointment."
   - "For a quick question to a business (hours, a price, whether something is in stock), use
     place_call with question; no names are given. Use check_call if you haven't heard back."

4. Test it: text {number} from your phone. A new number waits for approval (you'll get an email
   or see it under Approvals); approve it and {assistant} gets the text. Then call the number to
   hear {cfg.voice_name}.

5. Ask your web filter vendor (e.g. ForcePoint) to categorize {base.split('//')[-1]} as a business
   site, so filters don't block it as new or unknown.

Run this setup again any time with: sudo deploy/setup.sh --instance {instance}
"""


def offer_email(io: IO, env_file: str, to: str, text: str) -> bool:
    """Email the next steps to the owner (John, 2026-12-19: not only in the terminal window)."""
    from .mailer import send_message
    cfg, _ = _load(env_file)
    if not cfg.smtp_ready:
        io.say("(Email isn't set up, so these steps are only on screen and in the file above.)")
        return False
    if not io.yes(f"Email these next steps and the suggested instructions to {to}?", True):
        return False
    body = (f"The gateway for {cfg.owner_full_name or cfg.owner_name} is installed. Here is what to do next, "
            f"including the lines to add to {cfg.assistant_name}'s instructions in ChatGPT.\n" + text)
    try:
        send_message(cfg, to, f"{cfg.app_name or 'Gateway'}: setup complete, next steps", body)
    except Exception as e:  # report, don't fail the setup
        io.say(f"  The email couldn't be sent ({type(e).__name__}). Check Settings > Email (SMTP); the steps are "
               "saved in the file above.")
        return False
    io.say(f"  Sent to {to}.")
    return True


def run(env_file: str, instance: str, io: IO | None = None) -> int:
    io = io or IO()
    if os.geteuid() != 0:
        io.say("Run the setup as root (sudo deploy/setup.sh).")
        return 1
    cfg, db = _load(env_file)
    login = None
    try:
        heading(io, 1, "names and time zone")
        step_names(io, cfg, db)
        heading(io, 2, "settings from another gateway")
        step_copy(io, cfg, db, env_file)
        heading(io, 3, "email")
        email = step_email(io, cfg, db)
        heading(io, 4, "admin login")
        login = step_admin(io, cfg, db, email)
        step_owner_phone(io, cfg, db)
        heading(io, 5, "AgentLine agent and phone number")
        step_agentline(io, env_file)
        heading(io, 6, "connect AgentLine to this gateway")
        step_webhook(io, env_file, instance)
        heading(io, 7, "phone greeting")
        step_greeting(io, env_file)
    except Paused as e:
        io.say()
        io.say(f"Setup paused: {e}")
        io.say(f"Everything so far is saved. When ready, run: sudo deploy/setup.sh --instance {instance}")
        return 3
    except (KeyboardInterrupt, EOFError):
        io.say()
        io.say(f"Setup stopped. Everything so far is saved; run: sudo deploy/setup.sh --instance {instance}")
        return 130
    heading(io, 8, "what to do next")
    text = next_steps(env_file, instance, login)
    io.say(text)
    try:
        path = os.path.join(f"/var/lib/{instance}", "setup-summary.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, 0o600)
        io.say(f"(Saved to {path}.)")
    except OSError:
        pass
    offer_email(io, env_file, email, text)
    return 0
