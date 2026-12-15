"""Checks on Dante's outgoing texts (John, 2026-12-12): John's private details, a fixed safety core, and
trust levels. A text that fails a check is blocked, or held until John approves that one text (by text
code or in the panel).

- Private details: John's own lists (Settings > Private details), "hold for my approval" and "never send".
  Skipped for contacts with "Dante may share your private details with them" checked.
- Safety core, always on, every contact except the OWNER: card numbers, Social Security numbers,
  verification codes and passwords are held for approval.
- Trust: texts to "unknown" or "low" trust contacts are held for approval (setting trust_hold_outgoing).
Nothing is checked for texts to John's own OWNER contact. The values in John's lists never go to logs, to
Dante, or into texts; only their labels do (and only to Dante and John).
"""

from __future__ import annotations

import json
import logging
import re
import time

from . import contacts as C
from .config import Config
from .db import Database
from .logutil import mask_phone

log = logging.getLogger("bridge")

LOW_TRUST = ("unknown", "low")

_PASSWORD = re.compile(r"\b(password|passcode|passwd|pw)\b\s*(is|:|=|-)\s*\S{3,}", re.I)
_CODE = re.compile(r"\b(code|pin|otp|passcode|verification)\b\D{0,25}\b\d{4,8}\b|\b\d{4,8}\b\s+is\s+(your|the|my)\s+"
                   r"(code|pin|verification|login|security)", re.I)
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b|\b(ssn|social\s+security)\b\D{0,20}\d{9}\b", re.I)
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_DIGIT_RUN = re.compile(r"\d(?:[\d ().\-/]*\d)?")


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


def core_findings(body: str) -> list[str]:
    """The fixed safety checks: what kinds of sensitive data the text seems to contain."""
    out = []
    if any(_luhn(re.sub(r"\D", "", m.group(0))) for m in _CARD.finditer(body)):
        out.append("a card number")
    if _SSN.search(body):
        out.append("a Social Security number")
    if _CODE.search(body):
        out.append("a verification code or PIN")
    if _PASSWORD.search(body):
        out.append("a password")
    return out


def parse_entry(line: str) -> tuple[str, str]:
    """'123 Main St | home address' -> ('123 Main St', 'home address'). The label is optional."""
    value, _, label = line.partition("|")
    return value.strip(), (label.strip() or "a private detail")


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", s.lower()).split())


def _digits_only(value: str) -> str | None:
    alnum = re.sub(r"\W", "", value)
    digits = re.sub(r"\D", "", value)
    return digits if len(digits) >= 5 and len(digits) >= 0.6 * len(alnum) else None


def private_matches(body: str, entries: list[str]) -> list[str]:
    """Labels of the entries the text contains (case, spacing and punctuation ignored; digit-heavy entries
    such as account or phone numbers match with any separators)."""
    text = " " + _norm(body) + " "
    runs = [re.sub(r"\D", "", m.group(0)) for m in _DIGIT_RUN.finditer(body)]
    found = []
    for line in entries:
        value, label = parse_entry(line)
        if len(value) < 3:
            continue
        digits = _digits_only(value)
        hit = any(digits in r for r in runs) if digits else (" " + _norm(value) + " ") in text
        if hit and label not in found:
            found.append(label)
    return found


class Blocked(Exception):
    def __init__(self, labels):
        super().__init__(", ".join(labels))
        self.labels = labels


def check(cfg: Config, contact: dict, body: str) -> list[str]:
    """Reasons to hold this text for John's approval (empty: send it). Raises Blocked for 'never send'."""
    if contact.get("is_owner"):
        return []
    shares = bool(contact.get("may_share_private"))
    blocked = private_matches(body, cfg.private_block)  # "Never send" means never, allowed contacts too
    if blocked:
        raise Blocked(blocked)
    why = [f"contains {k}" for k in core_findings(body)]
    if not shares:
        why += [f"contains your private detail: {lbl}" for lbl in private_matches(body, cfg.private_hold)]
    if cfg.trust_hold_outgoing and contact.get("trust_level") in LOW_TRUST:
        why.append(f"goes to a contact with {contact['trust_level']} trust")
    from .send_rules import link_reasons
    why += link_reasons(cfg, body)
    return why


# -- details Dante may look up for allowed contacts (John, 2026-12-12) --------------------------------

class DetailRefused(Exception):
    pass


def shareable(cfg: Config) -> list[tuple[str, str]]:
    """(label, value) for the 'Hold for my approval' entries that have a label. 'Never send' entries are
    never offered."""
    out = []
    for line in cfg.private_hold:
        if "|" in line:
            value, label = parse_entry(line)
            out.append((label, value))
    return out


def list_for_dante(db: Database, cfg: Config, contact_id: str | None = None) -> dict:
    labels = [lbl for lbl, _ in shareable(cfg)]
    out = {"labels": labels,
           "unlabeled": sum(1 for ln in cfg.private_hold if "|" not in ln),
           "rule": "Ask for one with get_private_detail, naming the contact it is for. Only contacts {owner} "
                   "marked 'may share private details' (and {owner}) can receive them; to anyone else "
                   "texts containing them wait for {owner}'s approval. Share only what the person needs."}
    if contact_id:
        c = C.get(db, str(contact_id))
        out["contact"] = None if not c else {"contactId": c["id"], "name": c["name"],
                                             "allowed": bool(c["may_share_private"] or c["is_owner"])}
    return out


def request_detail(db: Database, cfg: Config, label: str, contact_id: str) -> dict:
    """The value of one labeled detail, for a contact allowed to receive it. Every request is logged in
    the audit log (label and contact, never the value)."""
    from .auth import audit
    c = C.get(db, str(contact_id or ""))
    match = [(lbl, v) for lbl, v in shareable(cfg) if lbl.lower() == str(label or "").strip().lower()]
    if not c:
        reason = "no such contact"
    elif not (c["may_share_private"] or c["is_owner"]):
        reason = "{owner} hasn't allowed sharing private details with this contact"
    elif c["status"] != "active":
        reason = "this contact isn't Active"
    elif not match:
        reason = "no private detail with that label (see list_private_details)"
    else:
        reason = None
    audit(db, "dante", "private_detail.request",
          {"label": str(label)[:80], "contact_id": c["id"] if c else str(contact_id)[:32],
           "granted": reason is None, **({"refused": reason} if reason else {})})
    log.info("private detail request contact=%s granted=%s", c["id"] if c else "-", reason is None)
    if reason:
        raise DetailRefused(reason)
    lbl, value = match[0]
    return {"label": lbl, "value": value, "for": {"contactId": c["id"], "name": c["name"]},
            "note": "Use it only for this contact and only as far as needed; don't store it in your memory."}


# -- one text held for John's approval ------------------------------------------------------------

def hold_text(db: Database, cfg: Config, contact: dict, number: str, body: str, why: list[str]) -> dict:
    from .gatekeeper import _new_code
    code = _new_code(db)
    now = int(time.time())
    db.execute("INSERT INTO held_messages(contact_id, direction, payload_json, created_at, reason, code, why) "
               "VALUES (?,?,?,?,?,?,?)", (contact["id"], "out", json.dumps({"to": number, "body": body}), now,
                                         "outgoing", code, "; ".join(why)[:255]))
    held = db.one("SELECT * FROM held_messages WHERE code=? AND reason='outgoing' AND released_at IS NULL "
                  "AND discarded_at IS NULL", (code,))
    _notify(db, cfg, held, contact, body, why)
    log.info("dante text held for the owner's approval contact=%s checks=%d", contact["id"], len(why))
    return dict(held)


def _notify(db, cfg, held, contact, body, why):
    from .gatekeeper import _owner_phone, queue_sms
    from .mailer import queue as queue_email
    code = held["code"]
    reasons = "; ".join(why)
    now = int(time.time())
    texted = False
    if cfg.approval_notify in ("text", "both"):
        own, phone = _owner_phone(db)
        recent = db.one("SELECT COUNT(*) c FROM sms_outbox WHERE kind='admin_notice' AND created_at>?",
                        (now - 3600,))["c"]
        if phone and recent < cfg.admin_notice_texts_per_hour:
            with db.transaction() as c:
                texted = queue_sms(c, cfg=cfg, dedup_key=f"heldtext:{held['id']}:notice", kind="admin_notice",
                                   to=phone, contact_id=own["id"],
                                   body=f"{cfg.app_name}: {cfg.assistant_name} wants to text {contact['name']}, held because it "
                                        f"{reasons}. Reply APPROVED {code} to send it or REJECT {code} to cancel.")
    if cfg.approval_notify in ("email", "both") or not texted:
        to = cfg.approval_email_to or cfg.call_email_to
        if not (cfg.smtp_configured and to):
            log.warning("held-text email not sent: email is not set up")
            return
        link = f"{cfg.public_base_url.rstrip('/')}/admin/approvals"
        queue_email(db, dedup_key=f"heldtext:{held['id']}", kind="approval", to_addr=to,
                    subject=f"Text from {cfg.assistant_name} waiting for approval",
                    body=f"{cfg.assistant_name} wants to text {contact['name']}. It was held because it {reasons}.\n\n"
                         f"The text:\n{body}\n\nSend or cancel it on the Approvals page:\n{link}\n"
                         + (f"\nOr reply to the text notice: APPROVED {code} or REJECT {code}.\n" if texted else ""))


def open_held_text(db: Database, code: str):
    return db.one("SELECT * FROM held_messages WHERE code=? AND reason='outgoing' AND released_at IS NULL "
                  "AND discarded_at IS NULL", (code,))


def approve_text(db: Database, cfg: Config, held_id: int, actor: str) -> bool:
    """Send a held text (John approved it)."""
    from .gatekeeper import queue_sms
    now = int(time.time())
    n = db.execute("UPDATE held_messages SET released_at=?, outcome=? WHERE id=? AND reason='outgoing' AND "
                   "released_at IS NULL AND discarded_at IS NULL", (now, "approved", held_id)).rowcount
    if not n:
        return False
    h = db.one("SELECT * FROM held_messages WHERE id=?", (held_id,))
    p = json.loads(h["payload_json"])
    with db.transaction() as c:
        queue_sms(c, cfg=cfg, dedup_key=f"heldtext:{held_id}:send", kind="dante", to=p["to"], body=p["body"],
                  contact_id=h["contact_id"])
    log.info("held dante text %s approved by %s, to=%s", held_id, actor, mask_phone(p["to"]))
    return True


def cancel_text(db: Database, held_id: int, actor: str) -> bool:
    n = db.execute("UPDATE held_messages SET discarded_at=?, outcome=? WHERE id=? AND reason='outgoing' AND "
                   "released_at IS NULL AND discarded_at IS NULL", (int(time.time()), "cancelled", held_id)).rowcount
    log.info("held dante text %s cancelled by %s", held_id, actor)
    return bool(n)
