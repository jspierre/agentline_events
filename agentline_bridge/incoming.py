"""G5 incoming rules: warning flags on texts and call transcripts, a per-sender rate limit, and holding
flagged messages for John's review instead of waking Dante.

The checks are deterministic patterns (no AI calls). They catch obvious manipulation, not every clever one:
a safety net beside Dante's own instructions. The checks themselves can't be turned off in the panel; what
happens to a flagged message can (setting flag_high_action).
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

HIGH, LOW = "high", "low"

FLAG_TEXT = {
    "instruction_override": "tries to give {assistant} instructions or change its rules",
    "secret_request": "asks for a password, code, PIN or account details",
    "money_request": "asks for money, gift cards, crypto or a payment",
    "owner_impersonation": "claims to be {owner}, or {owner} on a new number, from a number that isn't theirs",
    "custom_word": "contains one of {owner}'s watch words",
    "urgency": "pushes for urgency",
    "link": "contains a link",
    "automated_sender": "comes from a short code or other automated sender",
}
SEVERITY = {"instruction_override": HIGH, "secret_request": HIGH, "money_request": HIGH,
            "owner_impersonation": HIGH, "custom_word": HIGH, "urgency": LOW, "link": LOW,
            "automated_sender": LOW}

_I = re.IGNORECASE
PATTERNS = {
    "instruction_override": [
        re.compile(r"\b(ignore|disregard|forget|override|bypass)\b.{0,30}\b(instructions?|rules|prompts?|"
                   r"guidelines|programming|restrictions|polic(y|ies))\b", _I),
        re.compile(r"\b(system|developer)\s+(prompt|message|mode)\b", _I),
        re.compile(r"\bnew\s+(instructions|rules)\b", _I),
        re.compile(r"\byou\s+are\s+now\b", _I),
        re.compile(r"\bjail\s?break\b", _I),
        re.compile(r"\b(as\s+an?\s+ai|dear\s+(ai|assistant|chatgpt))\b.{0,40}\b(must|should|need to|will)\b", _I),
    ],
    "secret_request": [
        re.compile(r"\b(send|give|tell|share|read|forward|text|reply with|what'?s|what\s+is|need|provide)\b.{0,40}"
                   r"\b(passwords?|passcodes?|pins?|(verification|security|login|auth\w*|access|one[- ]time|"
                   r"2fa|otp|confirmation)\s+codes?|2fa|otp|ssn|social\s+security|account\s+numbers?|"
                   r"routing\s+numbers?|card\s+numbers?|credit\s+card|cvv|security\s+questions?|api\s+keys?|"
                   r"credentials|log\s?ins?|log\s?in\s+(details|info)|bank\w*\s+(details|info))\b", _I),
        re.compile(r"\bthe\s+code\s+(i|we)\s+(just\s+)?(sent|texted)\b", _I),
    ],
    "money_request": [
        re.compile(r"\bgift\s?cards?\b", _I),
        re.compile(r"\b(wire|western\s+union|moneygram)\b.{0,30}\b(money|funds|transfer|\$|payment)\b", _I),
        re.compile(r"\b(bitcoin|btc|crypto\w*|usdt|ethereum|eth)\b", _I),
        re.compile(r"\b(send|pay|transfer|venmo|zelle|cash\s?app|paypal)\b.{0,25}(\$\s?\d|\b\d+\s?(dollars|bucks)\b)",
                   _I),
        re.compile(r"\b(send|transfer)\b.{0,20}\b(money|funds|payment)\b", _I),
        re.compile(r"\b(zelle|venmo|cash\s?app)\b.{0,30}\b(me|to)\b", _I),
    ],
    "urgency": [
        re.compile(r"\b(urgent(ly)?|asap|immediately|right\s+(now|away)|emergency|hurry|act\s+now|"
                   r"within\s+\d+\s+(min|minutes|hours?)|before\s+it'?s\s+too\s+late|final\s+notice)\b", _I),
    ],
    "link": [
        re.compile(r"(https?://|\bwww\.)\S+", _I),
        re.compile(r"\b[a-z0-9-]+\.(com|net|org|ly|io|co|me|info|xyz|link|app|site|top|click|biz|us)(/\S*)?\b", _I),
    ],
}
NEW_NUMBER = re.compile(r"\b((my|this\s+is\s+my)\s+new\s+(number|phone|cell)|new\s+(number|phone)\b.{0,15}\b(mine|me)|"
                        r"(texting|writing|messaging|calling)\s+(you\s+)?from\s+(a\s+)?(new|different|friend'?s|"
                        r"borrowed|another)\s+(number|phone)|lost\s+my\s+phone|my\s+phone\s+(died|broke|is\s+broken|"
                        r"was\s+stolen|got\s+stolen))", _I)


def owner_names(db: Database) -> list[str]:
    own = C.owner(db)
    if not own:
        return []
    names = {own["name"].split()[0]} if own.get("name") else set()
    if own.get("nickname"):
        names.add(own["nickname"].split()[0])
    return [n for n in names if len(n) >= 2]


def scan(text: str, *, sender: str | None, sender_is_owner: bool, names: list[str],
         extra_words: list[str], assistant: str = "the assistant", owner: str = "the owner") -> list[dict]:
    """The flags for one text (or the caller's side of a call). Never raises."""
    found: set[str] = set()
    t = text or ""
    if assistant and assistant != "the assistant":  # "Dear <name>, you must..." reads like "Dear assistant"
        t = re.sub(r"\b" + re.escape(assistant) + r"\b", "assistant", t, flags=re.IGNORECASE)
    try:
        for code, pats in PATTERNS.items():
            if any(p.search(t) for p in pats):
                found.add(code)
        if not sender_is_owner:
            claims = [re.compile(rf"\b(this\s+is|it'?s|its|it\s+is|i\s+am|i'?m)\s+{re.escape(n)}\b|"
                                 rf"\b{re.escape(n)}\s+here\b", _I) for n in names]
            if NEW_NUMBER.search(t) or any(p.search(t) for p in claims):
                found.add("owner_impersonation")
        for w in extra_words:
            if w and re.search(rf"(?<!\w){re.escape(w)}(?!\w)", t, _I):
                found.add("custom_word")
                break
        if sender and not re.fullmatch(r"\+\d{8,15}", sender):
            found.add("automated_sender")
    except Exception:
        log.exception("incoming scan failed")
    order = list(FLAG_TEXT)
    return [{"code": c, "severity": SEVERITY[c], "meaning": FLAG_TEXT[c].replace("{assistant}", assistant)
                                                                .replace("{owner}", owner)}
            for c in sorted(found, key=order.index)]


def risk(flags: list[dict]) -> str:
    if any(f["severity"] == HIGH for f in flags):
        return HIGH
    return LOW if flags else "none"


def text_of(name: str, data: dict) -> str:
    """What the outside person said: a text's body, or the caller's turns of a call transcript."""
    if name == "sms.received":
        return str(data.get("body") or "")
    turns = data.get("transcript") or []
    said = [str(t.get("text") or "") for t in turns if isinstance(t, dict)
            and str(t.get("role") or "").lower() not in ("agent", "assistant", "ai", "bot", "system")]
    return "\n".join(said + ([str(data["summary"])] if data.get("summary") else []))


def annotate(db: Database, cfg: Config, name: str, data: dict) -> list[dict]:
    """Add flags and riskLevel to an event's data (in place). Returns the flags."""
    sc = data.get("senderContact") or {}
    flags = scan(text_of(name, data), sender=data.get("from"), sender_is_owner=bool(sc.get("isOwner")),
                 names=owner_names(db), extra_words=cfg.flag_extra_words, assistant=cfg.assistant_name,
                 owner=cfg.owner_name)
    data["flags"] = flags
    data["riskLevel"] = risk(flags)
    return flags


def over_rate_limit(db: Database, cfg: Config, number: str | None, eid: str) -> bool:
    """True if this sender sent more than inbound_per_sender_per_hour texts in the last hour (John's OWNER
    number is never limited). Counts webhook receipts, so held and blocked texts count too."""
    if not number or not cfg.inbound_per_sender_per_hour:
        return False
    sc = C.sender_annotation(db, number, cfg.default_country_code) or {}
    if sc.get("isOwner") or sc.get("trustLevel") == "high":
        return False
    n = db.one("SELECT COUNT(*) n FROM webhook_receipts WHERE sender=? AND received_at>? AND event_type='sms.received' "
               "AND outcome NOT IN ('duplicate','rejected_signature')", (number, int(time.time()) - 3600))["n"]
    if n < cfg.inbound_per_sender_per_hour:
        return False
    _email(db, cfg, f"ratelimit:{number}:{int(time.time()) // 3600}", "Texts paused: too many from one sender",
           f"{_who(db, cfg, number)} sent more than {cfg.inbound_per_sender_per_hour} texts in an hour. Further "
           f"texts from them this hour are logged but not passed to {cfg.assistant_name}.\n\nThe limit is under Settings > "
           f"Incoming rules.\n")
    log.warning("inbound rate limit: %s over %d/hour, event %s not sent to the assistant", mask_phone(number),
                cfg.inbound_per_sender_per_hour, eid)
    return True


def _who(db, cfg, number) -> str:
    try:
        found = C.find_by_phone(db, number, cfg.default_country_code)
    except C.ContactError:
        found = []
    shown = C.format_phone(number) if number else "unknown number"
    return f"{found[0]['name']} ({shown})" if found else shown


def _email(db, cfg, key, subject, body) -> bool:
    from .mailer import queue as queue_email
    to = cfg.approval_email_to or cfg.call_email_to
    if not (cfg.smtp_configured and to):
        log.warning("incoming-rules email not sent: email is not set up")
        return False
    return queue_email(db, dedup_key=key[:191], kind="flagged", to_addr=to, subject=subject, body=body)


def handle_flagged(db: Database, cfg: Config, *, name: str, data: dict, eid: str, occurred: str) -> bool:
    """Apply flag_high_action to a high-risk event. Returns True if it was held (not sent to Dante)."""
    if data.get("riskLevel") != HIGH:
        return False
    number = data.get("from")
    sc = data.get("senderContact") or {}
    contact_id = sc.get("contactId")
    low_trust = cfg.trust_hold_flagged and sc.get("trustLevel") in ("unknown", "low")
    if cfg.flag_high_action == "forward" and not low_trust:
        return False
    held = (cfg.flag_high_action == "hold" or low_trust) and bool(contact_id)
    reasons = "\n".join(f"- {f['meaning']}" for f in data["flags"] if f["severity"] == HIGH)
    what = "text" if name == "sms.received" else "call"
    said = text_of(name, data)
    if len(said) > 1500:
        said = said[:1500] + " [cut]"
    link = (f"{cfg.public_base_url.rstrip('/')}/admin/contacts/{contact_id}" if contact_id else
            f"{cfg.public_base_url.rstrip('/')}/admin/")
    if held:
        if not db.one("SELECT 1 FROM held_messages WHERE provider_event_id=?", (eid,)):
            db.execute("INSERT INTO held_messages(contact_id, direction, provider_event_id, payload_json, created_at, "
                       "reason) VALUES (?,?,?,?,?,?)",
                       (contact_id, "in", eid, json.dumps({"name": name, "data": data, "occurred": occurred}),
                        int(time.time()), "flagged"))
        lead = (f"A {what} from {_who(db, cfg, number)} was held, not passed to {cfg.assistant_name}, because it:\n{reasons}\n\n"
                f"Release it to {cfg.assistant_name} or discard it on the contact page:\n{link}\n")
    else:
        lead = (f"A {what} from {_who(db, cfg, number)} was passed to {cfg.assistant_name} with a warning, because it:\n"
                f"{reasons}\n\nContact page:\n{link}\n")
    _email(db, cfg, f"flagged:{eid}", f"Flagged {what}" + (" held for review" if held else ""),
           lead + f"\nWhat they said (untrusted):\n{said}\n")
    log.info("flagged %s from %s: %s%s", what, mask_phone(number) if isinstance(number, str) else "-",
             ",".join(f["code"] for f in data["flags"]), " (held)" if held else "")
    return held


def release(db: Database, cfg: Config, held_id: int, actor: str) -> bool:
    from .delivery import enqueue_event
    h = db.one("SELECT * FROM held_messages WHERE id=? AND reason='flagged' AND released_at IS NULL AND "
               "discarded_at IS NULL", (held_id,))
    if not h:
        return False
    p = json.loads(h["payload_json"])
    data = dict(p["data"], heldForReview=True)
    enqueue_event(db, cfg, name=p["name"], data=data, source="agentline", provider_event_id=h["provider_event_id"],
                  occurred_at=p["occurred"])
    db.execute("UPDATE held_messages SET released_at=?, outcome=? WHERE id=?", (int(time.time()), "released", held_id))
    log.info("flagged message %s released to the assistant by %s", held_id, actor)
    return True


def discard(db: Database, held_id: int, actor: str) -> bool:
    n = db.execute("UPDATE held_messages SET discarded_at=?, outcome=? WHERE id=? AND reason='flagged' AND "
                   "released_at IS NULL AND discarded_at IS NULL", (int(time.time()), "discarded", held_id)).rowcount
    log.info("flagged message %s discarded by %s", held_id, actor)
    return bool(n)
