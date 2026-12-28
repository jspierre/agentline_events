"""Admin authentication: argon2 passwords, TOTP (encrypted at rest, single use),
login throttling and audit logging."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import time

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.fernet import Fernet, InvalidToken

from .config import Config
from .db import Database

log = logging.getLogger("bridge")
_ph = PasswordHasher()
# Fixed dummy hash so unknown usernames cost the same time as real ones.
_DUMMY_HASH = _ph.hash("not-a-real-password-dummy")
ISSUER = "Gateway"  # fallback; the issuer shown in authenticator apps is the gateway's name
MIN_PASSWORD_LEN = 12


class AuthError(Exception):
    pass


def hash_password(pw: str) -> str:
    if len(pw) < MIN_PASSWORD_LEN:
        raise AuthError(f"password must be at least {MIN_PASSWORD_LEN} characters")
    return _ph.hash(pw)


def _fernet(cfg: Config) -> Fernet:
    if not cfg.data_key:
        raise AuthError("BRIDGE_DATA_KEY is not set")
    return Fernet(cfg.data_key.encode())


def encrypt(cfg: Config, value: str) -> str:
    return _fernet(cfg).encrypt(value.encode()).decode()


def decrypt(cfg: Config, token: str) -> str:
    try:
        return _fernet(cfg).decrypt(token.encode()).decode()
    except InvalidToken as e:
        raise AuthError("cannot decrypt (wrong BRIDGE_DATA_KEY?)") from e


def audit(db: Database, actor: str, action: str, detail: dict | None = None, ip: str | None = None):
    db.execute("INSERT INTO audit_log(at, actor, action, detail, ip) VALUES (?,?,?,?,?)",
               (int(time.time()), actor, action, json.dumps(detail or {}, sort_keys=True)[:4000], ip))


# --- users (CLI) -------------------------------------------------------------

def create_user(cfg: Config, db: Database, username: str, password: str) -> str:
    """Create an admin user and return the TOTP provisioning URI (otpauth://...)."""
    if not username or len(username) > 64:
        raise AuthError("bad username")
    if db.one("SELECT id FROM admin_users WHERE username=?", (username,)):
        raise AuthError("user exists")
    secret = pyotp.random_base32()
    db.execute("INSERT INTO admin_users(username, password_hash, totp_secret_enc, totp_confirmed, session_version,"
               " created_at, disabled) VALUES (?,?,?,?,?,?,?)",
               (username, hash_password(password), encrypt(cfg, secret), False, 1, int(time.time()), False))
    audit(db, "cli", "admin.create", {"username": username})
    from .settings import notify_change, refresh
    notify_change(db, "cli")  # running processes reload; the first user may adopt the call address as its email
    refresh(cfg, db, force=True)
    return pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name=cfg.app_name or ISSUER)


def reset_totp(cfg: Config, db: Database, username: str) -> str:
    secret = pyotp.random_base32()
    n = db.execute("UPDATE admin_users SET totp_secret_enc=?, totp_confirmed=?, totp_last_step=NULL, "
                   "session_version=session_version+1 WHERE username=?",
                   (encrypt(cfg, secret), False, username)).rowcount
    if not n:
        raise AuthError("no such user")
    audit(db, "cli", "admin.reset_totp", {"username": username})
    return pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name=cfg.app_name or ISSUER)


def set_password(db: Database, username: str, password: str, actor: str = "cli", ip: str | None = None) -> None:
    n = db.execute("UPDATE admin_users SET password_hash=?, session_version=session_version+1 WHERE username=?",
                   (hash_password(password), username)).rowcount
    if not n:
        raise AuthError("no such user")
    audit(db, actor, "admin.set_password", {"username": username}, ip)


USERNAME_RE = re.compile(r"[A-Za-z0-9._-]{3,64}")


def rename_user(db: Database, old: str, new: str, actor: str = "cli", ip: str | None = None) -> None:
    """Change a login name (v0.24.0). Signs the user out everywhere; audit entries keep the old name."""
    new = (new or "").strip()
    if not USERNAME_RE.fullmatch(new):
        raise AuthError("A login name is 3 to 64 characters: letters, digits, dot, underscore or hyphen.")
    row = db.one("SELECT id FROM admin_users WHERE username=?", (old,))
    if not row:
        raise AuthError("no such user")
    if new == old:
        raise AuthError("That is already the login name.")
    # Case-insensitive, so "John" can't sit beside "john" (MySQL compares names that way anyway).
    if db.one("SELECT id FROM admin_users WHERE LOWER(username)=LOWER(?) AND id<>?", (new, row["id"])):
        raise AuthError("That login name is taken.")
    db.execute("UPDATE admin_users SET username=?, session_version=session_version+1 WHERE id=?", (new, row["id"]))
    audit(db, actor, "admin.rename", {"old": old, "new": new}, ip)


def set_disabled(db: Database, username: str, disabled: bool) -> None:
    n = db.execute("UPDATE admin_users SET disabled=?, session_version=session_version+1 WHERE username=?",
                   (disabled, username)).rowcount
    if not n:
        raise AuthError("no such user")
    audit(db, "cli", "admin.disable" if disabled else "admin.enable", {"username": username})

# --- account email (v0.25.0) ---------------------------------------------------
# The owner's account email is the default for every notification address in System settings. A change
# takes effect only when confirmed from a link sent to the new address; the old address is told both
# when a change is asked for and when it happens.

EMAIL_TOKEN_TTL_S = 24 * 3600
EMAIL_RESEND_GAP_S = 60


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _when(cfg: Config) -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo(cfg.timezone)).strftime("%a %b %-d, %Y at %-I:%M %p %Z")


def _mail(cfg: Config, db: Database, key: str, to: str, subject: str, body: str) -> bool:
    from .mailer import queue
    if not (to and cfg.smtp_ready):
        return False
    return queue(db, dedup_key=f"{key}:{time.time_ns()}", kind="account", to_addr=to,
                 subject=f"{cfg.app_name}: {subject}", body=body)


def check_email(email: str) -> str:
    from .settings import _EMAIL_RE
    email = (email or "").strip()
    if len(email) > 254 or not _EMAIL_RE.match(email):
        raise AuthError("That isn't an email address.")
    return email


def request_email_change(cfg: Config, db: Database, user_id: int, new: str, ip: str | None = None) -> None:
    """Send a confirmation link to the new address and a notice to the current one."""
    new = check_email(new)
    row = db.one("SELECT username, email, email_token_sent_at FROM admin_users WHERE id=?", (user_id,))
    if not row:
        raise AuthError("no such user")
    if (row["email"] or "").lower() == new.lower():
        raise AuthError("That is already your account email.")
    if not cfg.smtp_ready:
        raise AuthError("Set up email (System settings > Connections > Email (SMTP)) first: the new address "
                        "is confirmed by a link sent to it.")
    now = int(time.time())
    if row["email_token_sent_at"] and now - row["email_token_sent_at"] < EMAIL_RESEND_GAP_S:
        raise AuthError("A confirmation email went out less than a minute ago. Please wait a moment.")
    token = secrets.token_urlsafe(32)
    db.execute("UPDATE admin_users SET email_pending=?, email_token_hash=?, email_token_expires=?, "
               "email_token_sent_at=? WHERE id=?", (new, _token_hash(token), now + EMAIL_TOKEN_TTL_S, now, user_id))
    link = f"{cfg.public_base_url.rstrip('/')}/admin/confirm-email/{token}"
    _mail(cfg, db, f"emailverify:{user_id}", new, "confirm your account email",
          f"Someone signed in to the {cfg.app_name} admin panel asked to make this address the account email.\n\n"
          f"To confirm, open this link within 24 hours and press Confirm:\n{link}\n\n"
          "If you didn't ask for this, ignore this email. Nothing changes unless the link is used.\n")
    if row["email"]:
        _mail(cfg, db, f"emailnotice:{user_id}", row["email"], "account email change requested",
              f"A change of the {cfg.app_name} account email to {new} was requested on {_when(cfg)}"
              f"{' from ' + ip if ip else ''}.\n\nIt takes effect only when confirmed from the new address. "
              f"If this wasn't you, sign in and change your password now:\n"
              f"{cfg.public_base_url.rstrip('/')}/admin/account\n")
    audit(db, row["username"], "admin.email_change_requested", {"new": new}, ip)


def pending_email_change(db: Database, token: str):
    """The admin row a confirmation link belongs to, or None if it's unknown or expired."""
    if not token or len(token) > 100:
        return None
    row = db.one("SELECT id, username, email, email_pending, email_token_hash, email_token_expires "
                 "FROM admin_users WHERE email_token_hash=?", (_token_hash(token),))
    if not row or not row["email_pending"] or not hmac.compare_digest(row["email_token_hash"], _token_hash(token)):
        return None
    if (row["email_token_expires"] or 0) < time.time():
        return None
    return row


def confirm_email_change(cfg: Config, db: Database, token: str, ip: str | None = None) -> dict:
    row = pending_email_change(db, token)
    if not row:
        raise AuthError("This link isn't valid any more: it was used, replaced by a newer request, or is over "
                        "24 hours old. Ask for a new one on the Account page.")
    old, new = row["email"], row["email_pending"]
    n = db.execute("UPDATE admin_users SET email=?, email_verified_at=?, email_pending=NULL, email_token_hash=NULL, "
                   "email_token_expires=NULL WHERE id=? AND email_token_hash=?",
                   (new, int(time.time()), row["id"], row["email_token_hash"])).rowcount
    if not n:
        raise AuthError("This link was just used.")
    _changed_email(cfg, db, row["username"], old, new, actor=row["username"], ip=ip)
    return {"username": row["username"], "old": old, "new": new}


def cancel_email_change(db: Database, user_id: int, actor: str, ip: str | None = None) -> None:
    db.execute("UPDATE admin_users SET email_pending=NULL, email_token_hash=NULL, email_token_expires=NULL "
               "WHERE id=?", (user_id,))
    audit(db, actor, "admin.email_change_cancelled", {}, ip)


def set_email(cfg: Config, db: Database, username: str, email: str) -> None:
    """From the server (CLI): set the account email directly, without a confirmation link."""
    email = check_email(email)
    row = db.one("SELECT id, email FROM admin_users WHERE username=?", (username,))
    if not row:
        raise AuthError("no such user")
    db.execute("UPDATE admin_users SET email=?, email_verified_at=?, email_pending=NULL, email_token_hash=NULL, "
               "email_token_expires=NULL WHERE id=?", (email, int(time.time()), row["id"]))
    _changed_email(cfg, db, username, row["email"], email, actor="cli", ip=None)


def _changed_email(cfg: Config, db: Database, username: str, old: str | None, new: str, actor: str, ip) -> None:
    from .settings import notify_change, refresh
    notify_change(db, actor)  # every process picks up the new account email
    refresh(cfg, db, force=True)
    audit(db, actor, "admin.email_changed", {"username": username, "old": old or "", "new": new}, ip)
    if old and old.lower() != new.lower():
        _mail(cfg, db, "emailchanged-old", old, "account email changed",
              f"The {cfg.app_name} account email was changed from this address to {new} on {_when(cfg)}.\n\n"
              "Notices that used the account email now go there. If this wasn't you, sign in and change your "
              f"password now:\n{cfg.public_base_url.rstrip('/')}/admin/account\n")
    _mail(cfg, db, "emailchanged-new", new, "account email confirmed",
          f"This is now the account email for the {cfg.app_name} admin panel. Notices set to use the account "
          "email (System settings) come here.\n")


def notify_account_change(cfg: Config, db: Database, user_id: int, what: str, ip: str | None = None) -> None:
    """Tell the account email that the password or login name changed."""
    row = db.one("SELECT email FROM admin_users WHERE id=?", (user_id,))
    if row and row["email"]:
        _mail(cfg, db, f"accountnotice:{user_id}", row["email"], f"{what} changed",
              f"The {what} for the {cfg.app_name} admin panel was changed on {_when(cfg)}"
              f"{' from ' + ip if ip else ''}.\n\nIf this wasn't you, sign in and change your password now, or "
              "reset it from the server.\n")



def notify_phone_added(cfg: Config, db: Database, user_id: int, name: str, ip: str | None = None) -> None:
    row = db.one("SELECT email FROM admin_users WHERE id=?", (user_id,))
    if row and row["email"]:
        _mail(cfg, db, f"crmphone:{user_id}", row["email"], "a phone can now open the CRM",
              f"{name} was set up to open the CRM on {_when(cfg)}{' from ' + ip if ip else ''}.\n\nIf this wasn't "
              f"you, sign in and remove it now:\n{cfg.public_base_url.rstrip('/')}/admin/account\n")


# --- login -------------------------------------------------------------------

def throttled(cfg: Config, db: Database, ip: str) -> bool:
    since = int(time.time()) - cfg.login_window_s
    n = db.one("SELECT COUNT(*) c FROM login_attempts WHERE ip=? AND at>? AND success=?", (ip, since, False))["c"]
    return n >= cfg.login_max_failures


def _attempt(db: Database, ip: str, username: str | None, stage: str, ok: bool):
    db.execute("INSERT INTO login_attempts(at, ip, username, stage, success) VALUES (?,?,?,?,?)",
               (int(time.time()), ip, (username or "")[:64], stage, ok))


def check_password(cfg: Config, db: Database, username: str, password: str, ip: str):
    """Returns the user row on success, else None. Logs failures for fail2ban."""
    user = db.one("SELECT * FROM admin_users WHERE username=?", (username,))
    ok = False
    try:
        ok = _ph.verify(user["password_hash"] if user else _DUMMY_HASH, password or "")
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        ok = False
    if not user or user["disabled"]:
        ok = False
    _attempt(db, ip, username, "password", ok)
    if not ok:
        log.warning("admin login failed from %s stage=password", ip)
        return None
    if _ph.check_needs_rehash(user["password_hash"]):
        db.execute("UPDATE admin_users SET password_hash=? WHERE id=?", (_ph.hash(password), user["id"]))
    return user


def check_totp(cfg: Config, db: Database, user_id: int, code: str, ip: str) -> bool:
    user = db.one("SELECT * FROM admin_users WHERE id=?", (user_id,))
    ok = False
    if user and not user["disabled"] and user["totp_secret_enc"] and code and code.strip().isdigit():
        totp = pyotp.TOTP(decrypt(cfg, user["totp_secret_enc"]))
        now = time.time()
        for drift in (0, -1, 1):  # current step first, then +/- one 30 s step
            step = int(now // 30) + drift
            if totp.at(step * 30) == code.strip() and step > (user["totp_last_step"] or 0):
                db.execute("UPDATE admin_users SET totp_last_step=?, totp_confirmed=?, last_login_at=? WHERE id=?",
                           (step, True, int(now), user_id))
                ok = True
                break
    _attempt(db, ip, user["username"] if user else None, "totp", ok)
    if not ok:
        log.warning("admin login failed from %s stage=totp", ip)
    return ok
