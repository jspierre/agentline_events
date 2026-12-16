"""Admin authentication: argon2 passwords, TOTP (encrypted at rest, single use),
login throttling and audit logging."""

from __future__ import annotations

import json
import logging
import re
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
