"""Opening the CRM with a fingerprint or face (passkeys / WebAuthn; John, 2026-12-28, v0.33.0).

A phone is added once: from the dashboard sign-in (password and code) or a one-time link the owner makes on the
Account page. After that the phone's own lock opens the CRM. The key never leaves the phone; the gateway keeps only
its public half. A passkey opens the CRM only, never the dashboard.
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from urllib.parse import urlsplit

from . import auth
from .config import Config
from .db import Database

log = logging.getLogger("bridge")
LINK_TTL_S = 3600
MAX_PHONES = 10


class PasskeyError(Exception):
    pass


def _site(cfg: Config) -> tuple[str, str]:
    """(host the passkey belongs to, origin the browser must report)."""
    u = urlsplit(cfg.public_base_url)
    return u.hostname or "localhost", f"{u.scheme}://{u.netloc}"


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# --- one-time links -------------------------------------------------------------------------------------

def make_link(cfg: Config, db: Database, user_id: int) -> str:
    token = secrets.token_urlsafe(24)
    now = int(time.time())
    db.execute("DELETE FROM crm_links WHERE expires_at<?", (now - 7 * 86400,))
    db.execute("INSERT INTO crm_links(user_id, token_hash, created_at, expires_at) VALUES (?,?,?,?)",
               (user_id, _hash(token), now, now + LINK_TTL_S))
    return f"{cfg.public_base_url.rstrip('/')}/crm/setup?key={token}"


def _live_user(db: Database, user_id) -> dict | None:
    u = db.one("SELECT * FROM admin_users WHERE id=?", (user_id,))
    return dict(u) if u and not u["disabled"] else None


def link_user(db: Database, token: str | None) -> dict | None:
    """Whose link this is, while it is unused and in time. Looking doesn't use it up: message apps open links to
    show a preview."""
    if not token or len(token) > 100:
        return None
    r = db.one("SELECT user_id FROM crm_links WHERE token_hash=? AND used_at IS NULL AND expires_at>?",
               (_hash(token), int(time.time())))
    return _live_user(db, r["user_id"]) if r else None


# --- phones ---------------------------------------------------------------------------------------------

def phones(db: Database, user_id: int) -> list[dict]:
    return [dict(r) for r in db.query("SELECT id, name, created_at, last_used_at FROM crm_passkeys WHERE user_id=? "
                                      "ORDER BY id", (user_id,))]


def get(db: Database, passkey_id, user_id) -> dict | None:
    r = db.one("SELECT id, name FROM crm_passkeys WHERE id=? AND user_id=?", (passkey_id, user_id))
    return dict(r) if r else None


def remove(db: Database, passkey_id: int, user: dict, ip: str | None = None) -> bool:
    n = db.execute("DELETE FROM crm_passkeys WHERE id=? AND user_id=?", (passkey_id, user["id"])).rowcount
    if n:
        auth.audit(db, user["username"], "crm.phone_removed", {"id": passkey_id}, ip)
    return bool(n)


def device_name(user_agent: str) -> str:
    ua = user_agent or ""
    kind = next((n for k, n in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android phone"),
                                ("Windows", "Windows computer"), ("Macintosh", "Mac"), ("Linux", "Linux computer"))
                 if k in ua), "Phone")
    return kind


def register_options(cfg: Config, db: Database, user: dict, challenge: bytes) -> str:
    from webauthn import base64url_to_bytes, generate_registration_options, options_to_json
    from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                          ResidentKeyRequirement, UserVerificationRequirement)
    have = db.query("SELECT credential_id FROM crm_passkeys WHERE user_id=?", (user["id"],))
    if len(have) >= MAX_PHONES:
        raise PasskeyError(f"{MAX_PHONES} phones are already set up. Remove one first.")
    host, _ = _site(cfg)
    return options_to_json(generate_registration_options(
        rp_id=host, rp_name="CRM", user_id=f"crm-{user['id']}".encode(), user_name=user["username"],
        user_display_name=cfg.owner_full or user["username"], challenge=challenge,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(r["credential_id"])) for r in have]))


def register(cfg: Config, db: Database, user: dict, credential: dict, challenge: bytes, *, name: str,
             token: str | None = None, ip: str | None = None) -> int:
    """Check the phone's answer, use up the link and store the public key. Returns the passkey's id."""
    from webauthn import verify_registration_response
    from webauthn.helpers import bytes_to_base64url
    host, origin = _site(cfg)
    try:
        v = verify_registration_response(credential=credential, expected_challenge=challenge, expected_rp_id=host,
                                         expected_origin=origin, require_user_verification=True)
    except Exception as e:                     # the library raises several kinds for a bad answer
        log.info("crm passkey refused at setup: %s", type(e).__name__)
        raise PasskeyError("The phone's answer couldn't be checked. Please try again.") from None
    cid, now = bytes_to_base64url(v.credential_id), int(time.time())
    with db.transaction() as c:
        if token and not c.execute("UPDATE crm_links SET used_at=? WHERE token_hash=? AND used_at IS NULL AND "
                                   "expires_at>?", (now, _hash(token), now)).rowcount:
            raise PasskeyError("This link was already used or is too old. Ask for a new one.")
        if c.execute("SELECT 1 FROM crm_passkeys WHERE credential_hash=?", (_hash(cid),)).fetchone():
            raise PasskeyError("This phone is already set up.")
        c.execute("INSERT INTO crm_passkeys(user_id, credential_hash, credential_id, public_key, sign_count, name, "
                  "created_at, last_used_at) VALUES (?,?,?,?,?,?,?,?)",
                  (user["id"], _hash(cid), cid, bytes_to_base64url(v.credential_public_key), v.sign_count,
                   name[:80], now, now))
    auth.audit(db, user["username"], "crm.phone_added", {"name": name[:80], "by_link": bool(token)}, ip)
    auth.notify_phone_added(cfg, db, user["id"], name, ip)
    return db.one("SELECT id FROM crm_passkeys WHERE credential_hash=?", (_hash(cid),))["id"]


def signin_options(cfg: Config, challenge: bytes) -> str:
    from webauthn import generate_authentication_options, options_to_json
    from webauthn.helpers.structs import UserVerificationRequirement
    return options_to_json(generate_authentication_options(
        rp_id=_site(cfg)[0], challenge=challenge, user_verification=UserVerificationRequirement.REQUIRED))


def sign_in(cfg: Config, db: Database, credential: dict, challenge: bytes, ip: str) -> tuple[dict, int]:
    """(user, passkey id) for a good answer; PasskeyError otherwise. Failures count like failed logins."""
    from webauthn import base64url_to_bytes, verify_authentication_response
    host, origin = _site(cfg)
    row = user = None
    try:
        cid = str(credential.get("id") or "")
        row = db.one("SELECT * FROM crm_passkeys WHERE credential_hash=?", (_hash(cid),))
        user = _live_user(db, row["user_id"]) if row else None
        if user:
            v = verify_authentication_response(
                credential=credential, expected_challenge=challenge, expected_rp_id=host, expected_origin=origin,
                credential_public_key=base64url_to_bytes(row["public_key"]),
                credential_current_sign_count=row["sign_count"], require_user_verification=True)
            db.execute("UPDATE crm_passkeys SET sign_count=?, last_used_at=? WHERE id=?",
                       (v.new_sign_count, int(time.time()), row["id"]))
            auth._attempt(db, ip, user["username"], "passkey", True)
            return user, row["id"]
    except Exception as e:
        log.info("crm passkey refused: %s", type(e).__name__)
    auth._attempt(db, ip, user["username"] if user else None, "passkey", False)
    log.warning("admin login failed from %s stage=passkey", ip)      # fail2ban counts these
    raise PasskeyError("This phone isn't set up for the CRM any more." if not user else
                       "That didn't work. Please try again.")


def parse(raw) -> dict:
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, dict):
        raise ValueError
    return raw
