"""Automatic contacts (John, 2026-12-28, v0.32.0; setting `auto_contacts`, off by default).

When the owner tells the assistant to add, call or text someone, that person becomes an approved contact at once
(Active, "may call", trust normal) instead of waiting for approval, and the owner gets a notice:
"... Reply NO 1234 to undo or AUTO OFF to stop automatic adding."

The gateway can't tell whether the owner really asked, or a manipulative message tricked the assistant. So:
- someone who contacted the owner first and still waits for approval is never allowed this way;
- nor is anyone opted out, Reject or Drop (an archived contact with the same number counts), with low trust, or
  with calls turned off or the status set to Pending by hand (a NO reply counts as by hand);
- "may share private details" is never turned on, and "may text" turned off by hand stays off;
- there is a daily limit, and nothing is allowed when the owner can't be told by text or email.
Whenever one of these applies, the usual approval rules decide. Calling hours, limits, the spending cap and the
private-detail checks apply as always.
"""
from __future__ import annotations

import json
import logging
import time

from . import contacts as C
from .config import Config
from .db import Database

log = logging.getLogger("bridge")
CODE_DAYS = 7                    # how long NO <code> works
BLOCKED = ("opt_out", "reject", "drop")
WHY = {
    "off": "automatic contacts are switched off",
    "blocked": "this person opted out or is blocked",
    "owner": "this is {owner}'s own contact",
    "low_trust": "{owner} gave this contact low trust",
    "by_hand": "{owner} turned this contact's calls or approval off",
    "came_first": "this person contacted {owner} first and is waiting for {owner}'s approval",
    "daily_limit": "today's limit for automatic contacts is reached",
    "no_notice": "{owner} can't be told by text or email right now",
}


def enabled(cfg: Config) -> bool:
    return bool(cfg.auto_contacts) and cfg.dante_contacts_access == "read_write"


def complete(contact: dict) -> bool:
    """Already someone the assistant may call without asking."""
    return contact["status"] == "active" and contact["may_call"] and contact["trust_level"] in ("normal", "high")


def _by_hand(actor: str) -> bool:
    return actor.startswith("admin:") or actor == "owner-text"


def _turned_off_by_hand(db: Database, contact: dict) -> bool:
    call = status = None                       # the latest change of each, whoever made it
    for r in db.query("SELECT actor, action, changes_json FROM contact_changes WHERE contact_id=? ORDER BY id",
                      (contact["id"],)):
        ch = json.loads(r["changes_json"])
        if "may_call" in ch and r["action"] != "create":   # an unticked box on a new contact is only the default
            call = (r["actor"], ch["may_call"][1])
        if "status" in ch:
            status = (r["actor"], ch["status"][1])
    return bool((call and not call[1] and _by_hand(call[0])) or
                (contact["status"] == "pending" and status and status[1] == "pending" and _by_hand(status[0])))


def _number_blocked(db: Database, numbers: list[str], but: str | None = None) -> bool:
    """A contact with this number, archived ones too, is opted out or blocked."""
    for n in numbers:
        if db.one("SELECT 1 FROM contact_points p JOIN contacts c ON c.id=p.contact_id WHERE p.kind='phone' AND "
                  "p.value=? AND c.id<>? AND c.status IN ('opt_out','reject','drop')", (n, but or "")):
            return True
    return False


def _channels(db: Database, cfg: Config) -> tuple[bool, bool]:
    """(text, email) the notice can go by now, following the approval setting; email also stands in for text."""
    from .gatekeeper import _owner_phone
    text = False
    if cfg.approval_notify in ("text", "both") and cfg.agentline_api_key and cfg.agentline_agent_id:
        recent = db.one("SELECT COUNT(*) c FROM sms_outbox WHERE kind='admin_notice' AND created_at>?",
                        (int(time.time()) - 3600,))["c"]
        text = bool(_owner_phone(db)[1]) and recent < cfg.admin_notice_texts_per_hour
    email = bool(cfg.smtp_configured and cfg.approval_to) and (cfg.approval_notify in ("email", "both") or not text)
    return text, email


def refusal(db: Database, cfg: Config, contact: dict | None, numbers: list[str], batch: bool = False) -> str | None:
    """Why this person can't be allowed automatically (a WHY key), or None."""
    if not enabled(cfg):
        return "off"
    if contact:
        if contact["is_owner"]:
            return "owner"
        if contact["status"] in BLOCKED:
            return "blocked"
        if contact["trust_level"] == "low":
            return "low_trust"
        if _turned_off_by_hand(db, contact):
            return "by_hand"
        if contact["status"] == "pending":
            req = db.one("SELECT reason, messaged_in FROM approval_requests WHERE contact_id=? AND resolved_at IS NULL "
                         "ORDER BY id DESC", (contact["id"],))
            if req and (req["messaged_in"] or req["reason"] != "outbound"):
                return "came_first"
            if db.one("SELECT 1 FROM held_messages WHERE contact_id=? AND direction='in' AND released_at IS NULL AND "
                      "discarded_at IS NULL", (contact["id"],)):
                return "came_first"
            if not req and contact["created_by"] != "dante":
                return "came_first"            # Pending for a reason the gateway or the owner had
    if _number_blocked(db, numbers, contact["id"] if contact else None):
        return "blocked"
    since = int(time.time()) - 86400
    used = db.one("SELECT COUNT(*) c FROM contact_grants WHERE created_at>? AND batch=?", (since, batch))["c"]
    if used >= (cfg.auto_contacts_batch_per_day if batch else cfg.auto_contacts_per_day):
        return "daily_limit"
    if not any(_channels(db, cfg)):
        return "no_notice"
    return None


def allow(db: Database, cfg: Config, contact: dict | None, *, number: str | None = None, name: str | None = None,
          added: bool = False, batch_code: str | None = None) -> tuple[dict | None, str | None]:
    """Make this person an approved contact and tell the owner. Returns (contact, None) when they are allowed,
    else (contact, reason): the usual rules then decide. contact None: `number` is added as a new contact.
    batch_code: one of a list (add_list), which shares a code and is told in one notice."""
    from .auth import audit
    from .gatekeeper import SYSTEM, _new_code, ensure_contact, set_status
    if contact and complete(contact):
        return contact, None
    numbers = [p["value"] for p in contact["phones"]] if contact else [number]
    why = refusal(db, cfg, contact, numbers, bool(batch_code))
    if why:
        return contact, why
    if contact is None:
        contact = ensure_contact(db, cfg, number, "pending", name=name)
        added = True
    before = {k: contact[k] for k in ("status", "may_call", "may_text", "trust_level")}
    code = batch_code or _new_code(db)
    db.execute("INSERT INTO contact_grants(contact_id, code, added, batch, before_json, created_at) VALUES (?,?,?,?,?,?)",
               (contact["id"], code, added, bool(batch_code), json.dumps(before), int(time.time())))
    fields = {"may_call": True}
    if contact["trust_level"] == "unknown":    # before the status: held texts are checked against the trust level
        fields["trust_level"] = "normal"
    contact = C.update(db, contact["id"], fields, SYSTEM, action="auto_allow")
    if contact["status"] == "pending":
        set_status(db, cfg, contact["id"], "active", SYSTEM)   # also sends the assistant's held texts
        contact = C.get(db, contact["id"])
    audit(db, "dante", "contact.auto_allow", {"contact_id": contact["id"], "added": added})
    if not batch_code:
        _notify(db, cfg, contact, code, added)
    log.info("contact=%s allowed automatically (added=%s)", contact["id"], added)
    return contact, None


def _who(contact: dict) -> str:
    number = C.format_phone(contact["phones"][0]["value"]) if contact["phones"] else ""
    return f"{contact['name']} ({number})" if number and number != contact["name"] else contact["name"]


LIST_MAX = 50


def add_list(db: Database, cfg: Config, people, **opts) -> dict:
    """Add several people at once (a photo of cards or a page of names). One notice, one code for the whole list."""
    from .gatekeeper import _new_code
    if not isinstance(people, list) or not 1 <= len(people) <= LIST_MAX:
        raise C.ContactError(f"contacts must be a list of 1 to {LIST_MAX} people")
    code = _new_code(db) if enabled(cfg) else None
    rows, allowed = [], []
    for i, p in enumerate(people):
        row = {"index": i}
        try:
            if not isinstance(p, dict):
                raise C.ContactError("each person must be an object")
            c = C.create(db, p, "dante", introduction_default=cfg.introduction_default,
                         may_call_default=cfg.new_contact_may_call, **opts)
            why = "off"
            if code:
                c, why = allow(db, cfg, c, added=True, batch_code=code)
            row.update(id=c["id"], name=c["name"], status="allowed" if not why else "added")
            if not why:
                allowed.append(c)
        except C.ContactError as e:
            row.update(status="not_added", error=cfg.name(str(e)))
        rows.append(row)
    if allowed:
        _notify_list(db, cfg, allowed, code)
    return {"added": sum(r["status"] != "not_added" for r in rows), "allowed": len(allowed), "people": rows,
            "detail": cfg.name("allowed: you may call and text them. added: calls and texts wait for {owner}'s "
                               "approval. not_added: see error; a number that is already on a contact isn't added "
                               "twice.")}


def _notify_list(db: Database, cfg: Config, people: list[dict], code: str) -> None:
    names = [c["name"] for c in people]
    shown = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
    n = "1 person was" if len(names) == 1 else f"{len(names)} people were"
    _tell(db, cfg, f"{n} added to your contacts and can now be called and texted by {cfg.assistant_name}: {shown}.",
          code, "contacts", "undo them all" if len(names) > 1 else "undo",
          more="Everyone added:\n" + "\n".join(f"- {_who(c)}" for c in people) + "\n\n")


def _notify(db: Database, cfg: Config, contact: dict, code: str, added: bool) -> None:
    can = "called and texted" if contact["may_text"] else "called"
    what = (f"{_who(contact)} was added to your contacts and can now be {can} by {cfg.assistant_name}." if added else
            f"{_who(contact)} can now be {can} by {cfg.assistant_name} without asking you.")
    _tell(db, cfg, what, code, f"contacts/{contact['id']}", "undo")


def _tell(db: Database, cfg: Config, what: str, code: str, page: str, undo_words: str, more: str = "") -> None:
    from .gatekeeper import _owner_phone, queue_sms
    from .mailer import queue as queue_email
    text, email = _channels(db, cfg)
    key = f"autocontact:{page[-32:]}:{code}:{int(time.time())}"
    if text:
        own, phone = _owner_phone(db)
        with db.transaction() as c:
            queue_sms(c, cfg=cfg, dedup_key=key,
                      kind="admin_notice", to=phone, contact_id=own["id"],
                      body=f"{what} Reply NO {code} to {undo_words} or AUTO OFF to stop automatic adding.")
    if email:
        link = f"{cfg.public_base_url.rstrip('/')}/admin/{page}"
        queue_email(db, dedup_key=key, kind="approval",
                    to_addr=cfg.approval_to, subject="Contact allowed automatically",
                    body=f"{what}\n\n{more}Nothing to do if that's what you wanted. To undo it, change the permissions on the "
                         f"contact page:\n{link}\n\n"
                         + (f"Or reply to the text notice: NO {code}.\n\n" if text else "")
                         + "To approve new contacts yourself again, switch off \"Contacts {assistant} adds are ready to "
                           "use\" in Settings > People and privacy > Contacts.\n".replace("{assistant}", cfg.assistant_name))


# --- the owner's replies -----------------------------------------------------------------------------------

def find_code(db: Database, code: str) -> dict | None:
    r = db.one("SELECT * FROM contact_grants WHERE code=? AND created_at>? ORDER BY id DESC",
               (code, int(time.time()) - CODE_DAYS * 86400))
    return dict(r) if r else None


def undo(db: Database, cfg: Config, grant: dict, actor: str = "owner-text") -> str:
    """NO <code>: no calls or texts to this person, or to everyone on that list. Returns the reply for the owner."""
    if not grant["batch"]:
        return _undo_one(db, cfg, grant, actor)
    rows = [dict(r) for r in db.query("SELECT * FROM contact_grants WHERE code=? AND batch=? AND created_at>? AND "
                                      "undone_at IS NULL", (grant["code"], True, grant["created_at"] - 3600))]
    if not rows:
        return "Already undone."
    for r in rows:
        _undo_one(db, cfg, r, actor)
    who = "that person" if len(rows) == 1 else f"the {len(rows)} people on that list"
    return f"Done: {cfg.assistant_name} can't call or text {who} any more."


def _undo_one(db: Database, cfg: Config, grant: dict, actor: str) -> str:
    from .auth import audit
    contact = C.get(db, grant["contact_id"])
    if not contact:
        return "That contact is no longer there."
    n = db.execute("UPDATE contact_grants SET undone_at=?, undone_by=? WHERE id=? AND undone_at IS NULL",
                   (int(time.time()), actor, grant["id"])).rowcount
    if not n:
        return f"Already undone: {contact['name']} can't be called or texted."
    before = json.loads(grant["before_json"])
    fields = {"may_call": False, "may_text": False}
    if contact["trust_level"] == "normal":
        fields["trust_level"] = before["trust_level"]
    if contact["status"] == "active":          # not someone who opted out or was blocked meanwhile
        fields["status"] = before["status"]
    C.update(db, contact["id"], fields, actor, action="auto_undo")
    db.execute("UPDATE outgoing_calls SET status='canceled', next_try_at=NULL, updated_at=? WHERE contact_id=? AND "
               "status IN ('held','retry_wait')", (int(time.time()), contact["id"]))
    audit(db, actor, "contact.auto_undo", {"contact_id": contact["id"]})
    live = db.one("SELECT 1 FROM outgoing_calls WHERE contact_id=? AND status IN ('approved','dialling','in_call')",
                  (contact["id"],))
    return (f"Done: {cfg.assistant_name} can't call or text {contact['name']} any more."
            + (" A call to them had already gone out." if live else ""))


def switch_off(db: Database, cfg: Config, actor: str = "owner-text") -> str:
    from . import settings as S
    from .auth import audit
    S.put(cfg, db, "auto_contacts", False, actor)
    audit(db, actor, "settings.auto_contacts_off", {})
    return ("Done: automatic adding is off. New people wait for your approval again. "
            "Switch it back on in the panel's settings.")
