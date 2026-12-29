"""Calls the assistant places (outgoing calls, John 2026-12-15; docs/FUTURE-GATEWAY-PLAN.md "Outgoing calls design").

Phase C2: place_call and its checks, John's approval for everything else, dialling with the per-call
instructions (outgoing_scripts.py), cancel_call, expiry of held calls, and call.outgoing events.

John's rules:
- Active contacts with "may call" are dialled at once, inside calling hours and the limits.
- Every other call waits for John's approval (text code or email, as held texts): Pending contacts, contacts
  with "may call" off, bare numbers (added to contacts when approved), calls outside calling hours, over the
  daily limit, over the spending cap or with a low AgentLine balance (John is told to add funds), and calls
  whose notes trip the private-detail checks (same rules as texts).
- OPT OUT, Reject and Drop contacts are never called. "Never send" details are refused outright.
- John may approve a call at any time, outside calling hours too. If he declines, the call is declined.
- An approved call is that one call only: it doesn't turn "may call" on. ALWAYS (text or Approvals page; John,
  2026-12-28) approves the call and also lets the assistant call that contact without asking: Active, "may call"
  on ("may text" with it), trust at least normal. Only the owner can do this; calling hours, limits and private details still apply.

Quick-question calls (John, 2026-12-19, v0.27.0): place_call with `question` instead of a purpose. The voice gives
no names ("Hi there. I was wondering what time you close today?"), with its own instructions
(outgoing_scripts.render_question). A number that isn't a contact is called at once (unless
quick_call_needs_approval) and is never added to contacts. Up to 4 tries (quick_call_retry_*_min), a shorter longest call
(quick_call_max_minutes); the usual limits, calling hours and private-detail checks still apply.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
import re
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

from . import contacts as C
from .config import Config
from .db import Database
from .logutil import mask_phone

log = logging.getLogger("bridge")

API = "https://api.agentline.cloud"
EVENT_NAME = "call.outgoing"
OPEN = ("held", "approved")                 # waiting for John or about to dial
FINISHED = ("done", "declined", "expired", "refused", "canceled", "failed")
LANG_RE = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})?$")
PURPOSE_MAX, BRIEF_MAX, NAME_MAX = 255, 4000, 120
QUESTION_MAX = 240
MIN_BALANCE = 0.50                          # AgentLine refuses calls below this (HTTP 402)

HOLD_TEXT = {
    "unknown_number": "the number isn't one of your contacts",
    "pending": "the contact is still Pending",
    "may_call_off": "you haven't allowed calls to this contact",
    "outside_hours": "it's outside calling hours",
    "daily_limit": "{assistant} has reached the daily call limit",
    "spending_cap": "it could go over the daily spending cap",
    "low_balance": "AgentLine's balance is too low",
    "private": "the notes for the call need your OK",
}
FUNDS = ("spending_cap", "low_balance")


class CallRefused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# --- small helpers --------------------------------------------------------------------------------------

def _clean_text(v, field: str, limit: int, required: bool, one_line: bool = False) -> str:
    if v is None:
        v = ""
    if not isinstance(v, str):
        raise CallRefused("invalid", f"{field} must be text")
    v = v.replace("\r\n", "\n").strip()
    if one_line:
        v = " ".join(v.split())
    if required and not v:
        raise CallRefused("invalid", f"{field} is required")
    if len(v) > limit:
        raise CallRefused("invalid", f"{field} is longer than {limit} characters")
    if any((ord(ch) < 32 and ch not in "\n\t") or ord(ch) == 127 for ch in v):
        raise CallRefused("invalid", f"{field} contains control characters")
    return v


def estimate_cents(cfg: Config, kind: str = "person") -> int:
    """The most one try could cost: the longest call at AgentLine's price (first minute charged in full)."""
    longest = cfg.quick_call_max_minutes if kind == "question" else cfg.call_out_max_minutes
    return int(math.ceil(max(1, longest) * cfg.call_out_rate * 100))


def calls_last_day(db: Database, now: int | None = None) -> int:
    now = now or int(time.time())
    return db.one("SELECT COUNT(*) c FROM outgoing_call_tries WHERE started_at>?", (now - 86400,))["c"]


def spent_last_day_cents(db: Database, now: int | None = None) -> int:
    now = now or int(time.time())
    r = db.one("SELECT SUM(cost_cents) s FROM outgoing_call_tries WHERE started_at>?", (now - 86400,))
    return int(r["s"] or 0)


def _hm(s: str) -> dt.time:
    h, m = s.split(":")
    return dt.time(int(h), int(m))


def in_calling_hours(cfg: Config, contact: dict | None = None, now: float | None = None) -> bool:
    if cfg.call_out_follow_quiet_hours:
        if contact and contact.get("is_owner") and cfg.quiet_owner_exempt:
            return True
        from .send_rules import quiet_until
        return quiet_until(cfg, now) is None
    start, end = _hm(cfg.call_out_start), _hm(cfg.call_out_end)
    if start == end:
        return True
    t = dt.datetime.fromtimestamp(now if now is not None else time.time(), ZoneInfo(cfg.timezone)).time()
    return (start <= t < end) if start < end else (t >= start or t < end)


def _balance_low(cfg: Config) -> float | None:
    """The balance when it is too low for this call, else None (unknown counts as fine: AgentLine decides)."""
    from . import billing
    acct = billing.account(cfg, refresh=True)
    if not acct.get("ok"):
        return None
    d = acct["data"]
    for allowance in (d.get("plan"), d.get("trial")):
        if allowance and (allowance.get("minutes_remaining") or 0) > 0:
            return None
    bal = d.get("balance")
    if bal is None:
        return None
    need = max(MIN_BALANCE, estimate_cents(cfg) / 100)
    return bal if bal < need else None


def _iso(ts: int) -> str:
    from .subscriptions import iso
    return iso(ts)


def get(db: Database, oc_id) -> dict | None:
    try:
        r = db.one("SELECT * FROM outgoing_calls WHERE id=?", (int(oc_id),))
    except (TypeError, ValueError):
        return None
    return dict(r) if r else None


def reasons_text(cfg: Config, row: dict, db: Database | None = None) -> list[str]:
    """John-readable reasons a call was held (private-detail reasons are worked out again from the notes)."""
    out = []
    for code in (row.get("hold_reasons") or "").split(","):
        if not code:
            continue
        if code != "private":
            out.append(cfg.name(HOLD_TEXT.get(code, code)))
            continue
        from . import outgoing
        contact = C.get(db, row["contact_id"], include_archived=True) if db is not None and row.get("contact_id") else None
        try:
            found = outgoing.check(cfg, contact or {"trust_level": "unknown"}, _notes(row))
        except outgoing.Blocked:
            found = []
        out += [("the notes contain " + w[len("contains "):]) if w.startswith("contains ") else w for w in found] \
            or [HOLD_TEXT["private"]]
    return out


def _notes(row: dict) -> str:
    return (row.get("purpose") or "") + "\n" + (row.get("brief") or "")


# --- AgentLine -------------------------------------------------------------------------------------------

def agentline_post(cfg: Config, path: str, payload: dict | None) -> tuple[int | None, dict | None, str | None]:
    """POST to AgentLine. Returns (http status, json body, error). Replaced in tests.
    payload None: no body at all, as AgentLine's guide shows for /hangup."""
    headers = {"Authorization": "Bearer " + cfg.agentline_api_key, "User-Agent": "dante-gateway"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(API + path, data=json.dumps(payload).encode() if payload is not None else b"",
                                 method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}"), None
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b"{}")
        except Exception:
            body = {}
        detail = body.get("detail") if isinstance(body, dict) else None
        return e.code, body if isinstance(body, dict) else None, (detail if isinstance(detail, str) else f"HTTP {e.code}")
    except Exception as e:
        return None, None, f"AgentLine unreachable ({type(e).__name__})"


# --- Dante's place_call ----------------------------------------------------------------------------------

def max_minutes(cfg: Config, row: dict | None) -> int:
    return cfg.quick_call_max_minutes if (row or {}).get("kind") == "question" else cfg.call_out_max_minutes


def quick_gaps(cfg: Config) -> list[int]:
    """Minutes before each further quick-question try; the first 0 ends the list."""
    out = []
    for g in (cfg.quick_call_retry_1_min, cfg.quick_call_retry_2_min, cfg.quick_call_retry_3_min):
        if not g or g <= 0:
            break
        out.append(int(g))
    return out


def tries_allowed(cfg: Config, row: dict) -> int:
    return 1 + len(quick_gaps(cfg)) if row.get("kind") == "question" else cfg.call_out_tries


def retry_gap_min(cfg: Config, row: dict) -> int:
    """Minutes from the try that just ended (row['tries']) to the next one."""
    if row.get("kind") == "question":
        gaps = quick_gaps(cfg)
        return gaps[min(max(row["tries"], 1), len(gaps)) - 1]
    return cfg.call_out_retry_gap_min


def _owner_named(cfg: Config, text: str) -> bool:
    """A quick question must not carry the owner's full name."""
    full = (cfg.owner_full or "").strip()
    return bool(full) and len(full.split()) > 1 and re.search(r"\b" + re.escape(full) + r"\b", text, re.I) is not None


def place_call(db: Database, cfg: Config, *, contact_id=None, to=None, purpose=None, brief=None, language=None,
               name=None, question=None, owner: str | None = None) -> dict:
    """owner: the owner asked for it in the CRM ("admin:<name>"). That is the approval, so it is placed at once;
    opted-out and blocked people and never-share details are refused as always."""
    if not cfg.outgoing_calls_enabled:
        raise CallRefused("disabled", "{owner} hasn't switched outgoing calls on")
    if not (cfg.agentline_api_key and cfg.agentline_agent_id):
        raise CallRefused("unavailable", "calling is not set up on the gateway")
    kind = "person"
    if question not in (None, ""):
        from . import outgoing_scripts as OS
        kind = "question"
        question = OS.tidy_question(_clean_text(question, "question", QUESTION_MAX, True, one_line=True))
        if len(question) < 3:
            raise CallRefused("invalid", "question is too short")
        purpose, name = question, None
    purpose = _clean_text(purpose, "purpose", PURPOSE_MAX, True, one_line=True)
    brief = _clean_text(brief, "brief", BRIEF_MAX, False)
    name = _clean_text(name, "name", NAME_MAX, False, one_line=True) or None
    if language is not None and language != "":
        if not isinstance(language, str) or not LANG_RE.match(language):
            raise CallRefused("invalid", "language must be a locale such as es-419 or fr-FR")
    else:
        language = None

    contact, number = _resolve(db, cfg, contact_id, to)
    if kind == "question" and _owner_named(cfg, purpose + "\n" + brief):
        raise CallRefused("names_not_allowed", "a quick question gives no names: leave {owner_full}'s name out "
                                               "(use a normal call if they need to know who it's for)")
    if contact:
        if contact["status"] == "opt_out":
            raise CallRefused("opted_out", "this contact opted out; {owner} never has them called")
        if contact["status"] in ("reject", "drop"):
            raise CallRefused("contact_not_allowed", "this contact is not allowed")
    from . import outgoing
    try:
        # A quick question is checked as if to a stranger who may receive nothing private; the trust rule
        # (for texts and calls to people) doesn't apply because nothing about {owner} is said.
        checked = {"trust_level": "high", "may_share_private": False} if kind == "question" else \
            (contact or {"trust_level": "unknown"})
        private = outgoing.check(cfg, checked, purpose + "\n" + brief)
    except outgoing.Blocked as e:
        raise CallRefused("private_detail", "your purpose or brief contains {owner}'s private detail (" +
                          ", ".join(e.labels) + ") that may never go to this person; leave it out") from None
    if kind == "question" and private:  # nothing private on an anonymous call, not even with approval
        raise CallRefused("private_detail", "a quick question carries none of {owner}'s private details: "
                          + "; ".join(private) + ". Leave it out")
    from . import money
    if not owner and not (contact and contact["is_owner"]) and money.mentions(db, cfg, purpose + "\n" + brief, voice=True):
        raise CallRefused("money", "the phone voice is never told what a client owes or paid: leave amounts, balances and "
                                   "overdue payments out, or let {owner} call")
    now = int(time.time())
    busy = db.one("SELECT id, status FROM outgoing_calls WHERE to_number=? AND (status IN ('held','approved','retry_wait') OR "
                  "(status IN ('dialling','in_call') AND updated_at>?)) ORDER BY id DESC",
                  (number, now - (cfg.call_out_max_minutes + 5) * 60))
    if busy:
        raise CallRefused("already_requested", f"a call to this number is already {busy['status']} "
                                               f"(outgoingCallId {busy['id']}); don't ask again")

    from . import auto_contacts
    if kind == "person" and not owner and auto_contacts.enabled(cfg):
        contact, why_not = auto_contacts.allow(db, cfg, contact, number=number, name=name)
        if not why_not:                        # the trust level may have changed
            private = outgoing.check(cfg, contact, purpose + "\n" + brief)

    reasons = []
    if not contact:
        if kind == "person" or cfg.quick_call_needs_approval:
            reasons.append("unknown_number")
    elif contact["status"] == "pending":
        reasons.append("pending")
    elif not contact["may_call"]:
        reasons.append("may_call_off")
    if private:
        reasons.append("private")
    if not in_calling_hours(cfg, contact):
        reasons.append("outside_hours")
    if calls_last_day(db, now) >= cfg.call_out_per_day:
        reasons.append("daily_limit")
    if spent_last_day_cents(db, now) + estimate_cents(cfg, kind) > int(round(cfg.call_out_daily_cap * 100)):
        reasons.append("spending_cap")
    if not owner and _balance_low(cfg) is not None:
        reasons.append("low_balance")
    if owner:
        reasons = []

    with db.transaction() as c:
        c.execute("INSERT INTO outgoing_calls(contact_id, to_number, contact_name, purpose, brief, language, status, "
                  "kind, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (contact["id"] if contact else None, number, name if not contact else None, purpose, brief or None,
                   language, "held" if reasons else "approved", kind, now, now))
        oc_id = c.execute("SELECT MAX(id) m FROM outgoing_calls WHERE to_number=? AND created_at=?",
                          (number, now)).fetchone()["m"]
    from .auth import audit
    if owner:
        db.execute("UPDATE outgoing_calls SET decided_at=?, decided_by=? WHERE id=?", (now, owner[:80], oc_id))
        audit(db, owner.replace("admin:", ""), "outgoing_call.place", {"id": oc_id, "contact_id": contact["id"] if contact else None})
        return _dial(db, cfg, get(db, oc_id), contact, mode="john")
    audit(db, "dante", "outgoing_call.request", {"id": oc_id, "contact_id": contact["id"] if contact else None,
                                                 "held": reasons, "kind": kind})
    row = get(db, oc_id)
    if reasons:
        return _hold(db, cfg, row, contact, reasons)
    return _dial(db, cfg, row, contact, mode="dante")


def _resolve(db: Database, cfg: Config, contact_id, to) -> tuple[dict | None, str]:
    if contact_id:
        contact = C.get(db, str(contact_id))
        if not contact:
            raise CallRefused("no_contact", "no such contact")
        numbers = [p["value"] for p in contact["phones"]]
        if to:
            try:
                number = C.normalize_phone(str(to), cfg.default_country_code)
            except C.ContactError as e:
                raise CallRefused("invalid", str(e)) from None
            if number not in numbers:
                raise CallRefused("invalid", "that number isn't on this contact")
        elif numbers:
            number = numbers[0]
        else:
            raise CallRefused("invalid", "this contact has no phone number")
        return contact, number
    if not to:
        raise CallRefused("invalid", "give contact_id (preferred) or to (a phone number)")
    try:
        number = C.normalize_phone(str(to), cfg.default_country_code)
    except C.ContactError as e:
        raise CallRefused("invalid", str(e)) from None
    from .gatekeeper import contact_for_number
    return contact_for_number(db, cfg, number), number


# --- holding for John -------------------------------------------------------------------------------------

def _hold(db: Database, cfg: Config, row: dict, contact: dict | None, reasons: list[str]) -> dict:
    from .gatekeeper import _new_code
    now = int(time.time())
    code = _new_code(db)
    db.execute("UPDATE outgoing_calls SET status='held', hold_reasons=?, code=?, expires_at=?, updated_at=? WHERE id=?",
               (",".join(reasons)[:255], code, now + cfg.call_out_hold_expiry_h * 3600, now, row["id"]))
    row = get(db, row["id"])
    why = reasons_text(cfg, row, db)
    _notify(db, cfg, row, contact, why)
    log.info("outgoing call %s held for the owner: %s", row["id"], ",".join(reasons))
    return {"status": "held", "outgoingCallId": row["id"], "contactId": row["contact_id"], "holdReasons": why,
            "detail": "Held for {owner}'s approval because " + "; ".join(why) + ". If {owner} approves, the call is placed "
                      "at once and you get a call.outgoing event; if {owner} declines or doesn't answer within "
                      f"{cfg.call_out_hold_expiry_h} hours, you get one too. Don't ask again meanwhile."}


def _who(row: dict, contact: dict | None) -> str:
    name = (contact or {}).get("name") or row.get("contact_name")
    return f"{name} ({C.format_phone(row['to_number'])})" if name else C.format_phone(row["to_number"])


def always_helps(row: dict, contact: dict | None) -> bool:
    """Whether ALWAYS would change anything: the person isn't yet someone the assistant may call without asking."""
    from .outgoing import LOW_TRUST
    if not contact:
        return row.get("kind") != "question"   # a quick question's number is never added to contacts
    return contact["status"] == "pending" or not contact["may_call"] or contact["trust_level"] in LOW_TRUST


def _allow_always(db: Database, cfg: Config, contact: dict, actor: str) -> dict:
    from .gatekeeper import set_status
    from .outgoing import LOW_TRUST
    if contact["status"] == "pending":
        contact = set_status(db, cfg, contact["id"], "active", actor)
        contact = C.get(db, contact["id"])     # resolving the request may have raised the trust level
    fields = {"may_call": True}
    if not contact["may_call"]:                # turning calls on turns texts on too (John, 2026-12-28); opted-out
        fields["may_text"] = True              # people never get here: approve() refuses their calls first
    if contact["trust_level"] in LOW_TRUST:    # never lowers "high"
        fields["trust_level"] = "normal"
    return C.update(db, contact["id"], fields, actor)


def _notify(db: Database, cfg: Config, row: dict, contact: dict | None, why: list[str]) -> None:
    from .gatekeeper import _owner_phone, queue_sms
    from .mailer import queue as queue_email
    code, now = row["code"], int(time.time())
    funds = any(r in FUNDS for r in (row.get("hold_reasons") or "").split(","))
    topup = f" Add funds first: {cfg.agentline_dashboard_url}" if funds and cfg.agentline_dashboard_url else ""
    who = _who(row, contact)
    always = always_helps(row, contact)
    texted = False
    if cfg.approval_notify in ("text", "both"):
        own, phone = _owner_phone(db)
        recent = db.one("SELECT COUNT(*) c FROM sms_outbox WHERE kind='admin_notice' AND created_at>?",
                        (now - 3600,))["c"]
        if phone and recent < cfg.admin_notice_texts_per_hour:
            purpose = row["purpose"] if len(row["purpose"]) <= 120 else row["purpose"][:117] + "..."
            with db.transaction() as c:
                texted = queue_sms(c, cfg=cfg, dedup_key=f"heldcall:{row['id']}:notice", kind="admin_notice",
                                   to=phone, contact_id=own["id"],
                                   body=f"{cfg.app_name}: {cfg.assistant_name} wants {cfg.voice_name} to call {who}: "
                                        f"{purpose} Held because {'; '.join(why)}.{topup} Reply APPROVED {code} to "
                                        + (f"call now, ALWAYS {code} to call now and let {cfg.assistant_name} call and text them "
                                           f"without asking from now on, or REJECT {code} to decline." if always else
                                           f"call now or REJECT {code} to decline."))
    if cfg.approval_notify in ("email", "both") or not texted:
        to = cfg.approval_to
        if not (cfg.smtp_configured and to):
            log.warning("held-call email not sent: email is not set up")
            return
        link = f"{cfg.public_base_url.rstrip('/')}/admin/approvals"
        funds_note = (f"\nAdd funds at AgentLine first: {cfg.agentline_dashboard_url}\n" if funds else "")
        queue_email(db, dedup_key=f"heldcall:{row['id']}", kind="approval", to_addr=to,
                    subject=f"Call from {cfg.assistant_name} waiting for approval",
                    body=f"{cfg.assistant_name} wants {cfg.voice_name} (the phone voice) to call {who}.\n"
                         f"Held because {'; '.join(why)}.\n{funds_note}\nWhy: {row['purpose']}\n\n"
                         f"{cfg.assistant_name}'s notes for the call:\n{row['brief'] or '(none)'}\n\n"
                         f"Approve (calls at once) or decline it on the Approvals page:\n{link}\n"
                         + (f"\nOr reply to the text notice: APPROVED {code}"
                            + (f", ALWAYS {code} (also lets {cfg.assistant_name} call and text them without asking from now on)"
                               if always else "") + f" or REJECT {code}.\n" if texted else "")
                         + f"\nIf nobody decides within {cfg.call_out_hold_expiry_h} hours, the request expires.\n")


def open_held(db: Database, code: str) -> dict | None:
    r = db.one("SELECT * FROM outgoing_calls WHERE code=? AND status='held'", (code,))
    return dict(r) if r else None


def approve(db: Database, cfg: Config, oc_id: int, actor: str, always: bool = False) -> dict | None:
    """John approved: add a bare number to contacts and dial now, whatever the hours or limits.
    always: also let the assistant call this contact without asking from now on (see _allow_always)."""
    now = int(time.time())
    n = db.execute("UPDATE outgoing_calls SET status='approved', decided_at=?, decided_by=?, updated_at=? "
                   "WHERE id=? AND status='held'", (now, actor[:80], now, oc_id)).rowcount
    if not n:
        return None
    row = get(db, oc_id)
    contact = C.get(db, row["contact_id"]) if row["contact_id"] else None
    if not contact and row["kind"] == "question":  # never added to contacts; an existing one still counts
        from .gatekeeper import contact_for_number
        contact = contact_for_number(db, cfg, row["to_number"])
    elif not contact:
        from .gatekeeper import SYSTEM, contact_for_number, ensure_contact
        contact = contact_for_number(db, cfg, row["to_number"]) or ensure_contact(
            db, cfg, row["to_number"], "active", actor=SYSTEM, name=row["contact_name"])
        db.execute("UPDATE outgoing_calls SET contact_id=? WHERE id=?", (contact["id"], oc_id))
        row = get(db, oc_id)
    from .auth import audit
    audit(db, actor.replace("admin:", ""), "outgoing_call.approve", {"id": oc_id})
    if contact and contact["status"] in ("opt_out", "reject", "drop"):  # changed while it waited
        _finish(db, row, "refused")
        _event(db, cfg, row, "failed", "the contact's status changed while the call waited; not called")
        return get(db, oc_id)
    if always and contact:
        contact = _allow_always(db, cfg, contact, actor)
        audit(db, actor.replace("admin:", ""), "outgoing_call.always", {"id": oc_id, "contact_id": contact["id"]})
    _dial(db, cfg, row, contact, mode="john")
    return get(db, oc_id)


def decline(db: Database, cfg: Config, oc_id: int, actor: str) -> bool:
    now = int(time.time())
    n = db.execute("UPDATE outgoing_calls SET status='declined', decided_at=?, decided_by=?, updated_at=? "
                   "WHERE id=? AND status='held'", (now, actor[:80], now, oc_id)).rowcount
    if n:
        from .auth import audit
        audit(db, actor.replace("admin:", ""), "outgoing_call.decline", {"id": oc_id})
        _event(db, cfg, get(db, oc_id), "declined", "{owner} declined this call. Don't ask again unless {owner} tells you to.")
    return bool(n)


def cancel(db: Database, cfg: Config, oc_id, actor: str = "dante") -> dict:
    """Dante withdraws a call: a held one is cancelled; a call in progress gets a (best effort) hang-up."""
    row = get(db, oc_id)
    if not row:
        raise CallRefused("not_found", "no such outgoing call")
    now = int(time.time())
    if row["status"] in OPEN or row["status"] == "retry_wait":
        n = db.execute("UPDATE outgoing_calls SET status='canceled', next_try_at=NULL, updated_at=? WHERE id=? AND "
                       "status IN ('held','approved','retry_wait')", (now, row["id"])).rowcount
        if n:
            log.info("outgoing call %s cancelled by %s", row["id"], actor)
            return {"status": "cancelled", "outgoingCallId": row["id"],
                    "detail": "No more tries." if row["status"] == "retry_wait" else "It won't be placed."}
        row = get(db, oc_id)
    if row["status"] in ("dialling", "in_call"):
        t = db.one("SELECT call_id FROM outgoing_call_tries WHERE outgoing_call_id=? AND call_id IS NOT NULL "
                   "ORDER BY try_no DESC", (row["id"],))
        if t:
            status, _, err = agentline_post(cfg, f"/v1/calls/{t['call_id']}/hangup", None)
            log.info("outgoing call %s hang-up requested by %s: %s", row["id"], actor, status or err)
            return {"status": "hangup_requested", "outgoingCallId": row["id"], "callId": t["call_id"],
                    "detail": "Asked AgentLine to end the call (best effort; it may already have ended)."}
    raise CallRefused("not_open", f"this call is already {row['status']}")


def expire_due(db: Database, cfg: Config) -> int:
    now = int(time.time())
    n = 0
    for r in db.query("SELECT id FROM outgoing_calls WHERE status='held' AND expires_at<=?", (now,)):
        if db.execute("UPDATE outgoing_calls SET status='expired', updated_at=? WHERE id=? AND status='held'",
                      (now, r["id"])).rowcount:
            n += 1
            _event(db, cfg, get(db, r["id"]), "expired",
                   f"{{owner}} didn't decide within {cfg.call_out_hold_expiry_h} hours, so the request lapsed.")
    return n


# --- dialling ---------------------------------------------------------------------------------------------

def _finish(db: Database, row: dict, status: str) -> None:
    db.execute("UPDATE outgoing_calls SET status=?, updated_at=? WHERE id=?", (status, int(time.time()), row["id"]))


def _dial(db: Database, cfg: Config, row: dict, contact: dict, mode: str) -> dict:
    """mode: dante (place_call), john (he approved it) or retry (the worker's next try)."""
    from . import outgoing_scripts as OS
    if row.get("kind") == "question":  # no names: only the question (v0.27.0)
        script = OS.current(db, "question")
        prompt = OS.render_question(cfg, script, row["purpose"], row["brief"] or "")
        greeting = OS.question_words(cfg, row["purpose"])
    else:
        script = OS.current(db)
        prompt = OS.render(cfg, db, script, contact, row["purpose"], row["brief"] or "(no further notes)",
                           voice_notes=(contact or {}).get("voice_notes"))
        greeting = OS.opening_words(cfg, db, contact)
    payload = {"agent_id": cfg.agentline_agent_id, "to_number": row["to_number"], "system_prompt": prompt,
               "initial_greeting": greeting, "stay_on_line": False}
    if row["language"]:
        payload["speech_language"] = row["language"]
    now = int(time.time())
    try_no = row["tries"] + 1
    with db.transaction() as c:
        c.execute("UPDATE outgoing_calls SET status='dialling', tries=?, script_version=?, updated_at=? WHERE id=?",
                  (try_no, script["version"], now, row["id"]))
        c.execute("INSERT INTO outgoing_call_tries(outgoing_call_id, try_no, started_at, status, cost_cents) "
                  "VALUES (?,?,?,?,?)", (row["id"], try_no, now, "dialling", estimate_cents(cfg, row.get("kind"))))
    status, body, err = agentline_post(cfg, "/v1/calls", payload)
    call_id = body.get("id") if isinstance(body, dict) and isinstance(body.get("id"), str) else None
    ok = status is not None and 200 <= status < 300 and call_id
    with db.transaction() as c:
        c.execute("UPDATE outgoing_call_tries SET status=?, call_id=?, http_status=?, error=?, cost_cents=? "
                  "WHERE outgoing_call_id=? AND try_no=?",
                  ("in_progress" if ok else "failed", call_id, status, None if ok else (err or "no call id")[:255],
                   estimate_cents(cfg, row.get("kind")) if ok else 0, row["id"], try_no))
        c.execute("UPDATE outgoing_calls SET status=?, updated_at=? WHERE id=?",
                  ("in_call" if ok else "failed", int(time.time()), row["id"]))
    who = _who(row, contact)
    if ok:
        log.info("outgoing call %s dialled to=%s call=%s", row["id"], mask_phone(row["to_number"]), call_id)
        detail = f"{cfg.voice_name} is calling {who} now."
        if mode == "john":
            _event(db, cfg, get(db, row["id"]), "approved", ("{owner} approved it. " if row["code"] else "{owner} asked for this call in the CRM. ") + detail, call_id=call_id)
        _set_fact(db, cfg, get(db, row["id"]), contact)
        return {"status": "dialling", "outgoingCallId": row["id"], "callId": call_id,
                "contactId": contact["id"] if contact else None, "kind": row.get("kind") or "person",
                "detail": detail + " The transcript arrives as a call.completed event when the call ends. Don't "
                                   "call again to check."}
    log.warning("outgoing call %s not placed: %s", row["id"], status or err)
    if status == 402 and mode != "john":  # AgentLine: balance too low. Ask John to add funds and approve.
        db.execute("UPDATE outgoing_calls SET status='held', updated_at=? WHERE id=?", (int(time.time()), row["id"]))
        db.execute("DELETE FROM outgoing_call_tries WHERE outgoing_call_id=? AND try_no=?", (row["id"], try_no))
        db.execute("UPDATE outgoing_calls SET tries=? WHERE id=?", (row["tries"], row["id"]))
        return _hold(db, cfg, get(db, row["id"]), contact, ["low_balance"])
    reason = ("AgentLine's balance is too low; {owner} needs to add funds" if status == 402 else
              f"AgentLine didn't place it ({err or status})")
    if mode != "dante":
        _event(db, cfg, get(db, row["id"]), "failed",
               (f"{{owner}} {'approved' if row['code'] else 'asked for'} it, but {reason}." if mode == "john" else f"The next try couldn't be placed: {reason}."))
        if row["code"] or mode != "john":              # else the owner is looking at the CRM, which says so
            _tell_john(db, cfg, row, f"the call to {who} couldn't be placed: {reason}.")
        return {"status": "failed", "outgoingCallId": row["id"], "detail": reason}
    raise CallRefused("call_failed", reason)


def _tell_john(db: Database, cfg: Config, row: dict, what: str) -> None:
    from .gatekeeper import _owner_phone, queue_sms
    own, phone = _owner_phone(db)
    if phone and cfg.approval_notify in ("text", "both"):
        with db.transaction() as c:
            queue_sms(c, cfg=cfg, dedup_key=f"heldcall:{row['id']}:failed", kind="admin_reply", to=phone,
                      contact_id=own["id"], body=f"{cfg.app_name}: {what}")


def _event(db: Database, cfg: Config, row: dict, stage: str, detail: str, call_id: str | None = None,
           extra: dict | None = None) -> None:
    from .delivery import enqueue_event
    contact = C.get(db, row["contact_id"], include_archived=True) if row.get("contact_id") else None
    at = _iso(int(time.time()))
    # agentId: the delivery filter matches subscriptions on it; without it no call.outgoing event was ever sent.
    data = {"agentId": cfg.agentline_agent_id, "outgoingCallId": row["id"], "kind": row.get("kind") or "person",
            "stage": stage, "to": row["to_number"],
            "contactId": row.get("contact_id"), "contactName": (contact or {}).get("name") or row.get("contact_name"),
            "purpose": row["purpose"], "holdReasons": reasons_text(cfg, row, db) if stage == "held" else [],
            "callId": call_id, "detail": detail, "at": at, "synthetic": False, **(extra or {})}
    try:
        enqueue_event(db, cfg, name=EVENT_NAME, data=data, source="gateway",
                      provider_event_id=f"oc:{row['id']}:{stage}:{row['tries']}:{row['status']}", occurred_at=at)
    except Exception:
        log.exception("call.outgoing event for %s not queued", row["id"])


# --- C3: results, retries, the longest call, return calls -------------------------------------------------

END_TYPES = ("call.completed", "call.failed", "call.no-answer", "call.busy", "call.canceled", "call.cancelled")
FACT_KEY = "recent_call"
FACT_MAX = 400          # AgentLine's documented maximum for a contact fact
RECONCILE_AFTER_S = 30 * 60   # no end webhook this long after the longest call: ask AgentLine


def try_for_call(db: Database, call_id) -> dict | None:
    if not isinstance(call_id, str) or not call_id:
        return None
    r = db.one("SELECT * FROM outgoing_call_tries WHERE call_id=?", (call_id,))
    return dict(r) if r else None


def number_for_call(db: Database, call_id) -> str | None:
    """The number an outgoing call of ours went to (mid-call questions: call.utterance has no number)."""
    t = try_for_call(db, call_id)
    if not t:
        return None
    r = db.one("SELECT to_number FROM outgoing_calls WHERE id=?", (t["outgoing_call_id"],))
    return r["to_number"] if r else None


def _turns(raw) -> list[dict]:
    from .agentline import _transcript
    return _transcript(raw)


def classify(etype: str, src: dict) -> tuple[str, str | None]:
    """(answered | voicemail | no_answer | busy | failed, AgentLine's reason)."""
    status = str(src.get("status") or "").lower().replace("_", "-")
    reason = src.get("reason") or src.get("failure_reason")
    reason = reason if isinstance(reason, str) else None
    turns = _turns(src.get("transcript"))
    agent_spoke = any(x["role"] == "agent" for x in turns)
    if "voicemail" in (reason or "").lower() or "voice mail" in (reason or "").lower():
        return "voicemail", reason
    if etype == "call.completed" and status in ("", "completed"):
        return "answered", reason
    if status in ("no-answer", "noanswer") or etype == "call.no-answer":
        return ("voicemail" if agent_spoke else "no_answer"), reason
    if status == "busy" or etype == "call.busy":
        return "busy", reason
    return "failed", reason


def cost_cents(cfg: Config, result: str, duration) -> int:
    """AgentLine bills connected time (voicemail too), the first minute in full."""
    if result not in ("answered", "voicemail"):
        return 0
    try:
        secs = max(0, int(duration or 0))
    except (TypeError, ValueError):
        secs = 0
    return int(math.ceil(max(1, math.ceil(secs / 60)) * cfg.call_out_rate * 100))


def handle_end(db: Database, cfg: Config, etype: str, env: dict) -> str | None:
    """An outgoing call of ours ended (webhook or reconciliation). Returns the receipt outcome, or None when
    the call isn't one of ours (then the usual webhook handling applies)."""
    p = env.get("payload") if isinstance(env.get("payload"), dict) else {}
    src = {**env, **p}
    t = try_for_call(db, src.get("call_id") or src.get("id"))
    if not t:
        return None
    result, reason = classify(etype, src)
    now = int(time.time())
    duration = src.get("duration_seconds")
    n = db.execute("UPDATE outgoing_call_tries SET status=?, ended_at=?, duration_s=?, cost_cents=? WHERE id=? AND "
                   "status IN ('dialling','in_progress','hangup_sent')",
                   (result, now, int(duration) if isinstance(duration, (int, float)) else None,
                    0 if src.get("test") is True else cost_cents(cfg, result, duration), t["id"])).rowcount
    if not n:
        return "outgoing_duplicate"
    row = get(db, t["outgoing_call_id"])
    contact = C.get(db, row["contact_id"], include_archived=True) if row["contact_id"] else None
    if etype == "call.completed" and row["kind"] == "person" and src.get("test") is not True:
        from .clients import keep_call
        keep_call(db, {**src, "call_id": t["call_id"], "direction": "outbound", "to_number": row["to_number"]})
    spent = db.one("SELECT SUM(cost_cents) s FROM outgoing_call_tries WHERE outgoing_call_id=?", (row["id"],))["s"] or 0
    db.execute("UPDATE outgoing_calls SET cost_cents=?, result=?, result_detail=?, updated_at=? WHERE id=?",
               (int(spent), result, (reason or "")[:255] or None, now, row["id"]))
    row = get(db, row["id"])
    log.info("outgoing call %s try %s ended: %s", row["id"], t["try_no"], result)
    if result == "answered":
        if contact:
            C.record_conversation(db, [contact["id"]], now)
        _finish(db, row, "done")
        _deliver_result(db, cfg, row, contact, src, result)
        return "outgoing_answered"
    # A quick question leaves no message on a recording, so a recording counts as no answer there.
    stop_after_voicemail = (result == "voicemail" and row.get("kind") != "question"
                            and not cfg.call_out_retry_after_voicemail)
    if not stop_after_voicemail and row["tries"] < tries_allowed(cfg, row):
        when = next_allowed(cfg, contact, now + retry_gap_min(cfg, row) * 60)
        db.execute("UPDATE outgoing_calls SET status='retry_wait', next_try_at=?, updated_at=? WHERE id=?",
                   (when, now, row["id"]))
        row = get(db, row["id"])
        _event(db, cfg, row, "retry_scheduled",
               f"{_result_words(cfg, result)}. Try {row['tries'] + 1} of {tries_allowed(cfg, row)} is scheduled for "
               f"{_local(cfg, when)}.", call_id=t["call_id"], extra={"result": result, "nextTryAt": _iso(when),
                                                                     "tries": row["tries"],
                                                                     "triesAllowed": tries_allowed(cfg, row)})
        return "outgoing_retry"
    _finish(db, row, "done")
    _deliver_result(db, cfg, row, contact, src, result)
    return "outgoing_" + result


def _result_words(cfg: Config, result: str) -> str:
    return {"voicemail": f"Nobody answered; {cfg.voice_name} left a voicemail",
            "no_answer": "Nobody answered", "busy": "The line was busy",
            "failed": "The call didn't connect"}.get(result, result)


def _local(cfg: Config, ts: int) -> str:
    d = dt.datetime.fromtimestamp(ts, ZoneInfo(cfg.timezone))
    return d.strftime("%-I:%M %p").lower() + d.strftime(" on %a %b %-d") + f" ({cfg.timezone})"


def _routing(cfg: Config) -> str:
    r = cfg.call_out_routing
    return cfg.call_routing if r == "same" else r


def _deliver_result(db: Database, cfg: Config, row: dict, contact: dict | None, src: dict, result: str) -> None:
    """The final result: always a call.outgoing event; the transcript to Dante and/or John by the routing."""
    from .delivery import enqueue_event
    routing = _routing(cfg)
    email_ok = cfg.smtp_configured and routing in ("email", "both")
    to_dante = routing in ("dante", "both") or (routing == "email" and not cfg.smtp_configured)
    turns = _turns(src.get("transcript"))
    call_id = src.get("call_id") or src.get("id")
    if result == "answered":
        words = f"{cfg.voice_name} reached {(contact or {}).get('name') or row['to_number']}"
    else:
        words = _result_words(cfg, result) + (f" after {row['tries']} tries" if row["tries"] > 1 else "")
    stage = {"answered": "completed", "voicemail": "voicemail_left"}.get(result, "no_answer")
    _event(db, cfg, row, stage, words + "." + (" The transcript follows as a call.completed event." if to_dante
                                               and turns else ""),
           call_id=call_id, extra={"result": result, "tries": row["tries"],
                                   "durationSeconds": src.get("duration_seconds")})
    if to_dante and turns:
        from .agentline import _sender_contact
        from .incoming import annotate
        at = _iso(int(time.time()))
        data = {"callId": call_id, "providerEventId": src.get("event_id"), "agentId": cfg.agentline_agent_id,
                "eventType": "call.completed", "from": cfg.agentline_number or src.get("from_number"),
                "to": row["to_number"], "direction": "outbound", "status": result,
                "durationSeconds": src.get("duration_seconds"), "isOwnerCall": False, "summary": src.get("summary"),
                "failureReason": None, "occurredAt": at, "synthetic": False, "transcript": turns,
                "outgoingCallId": row["id"], "kind": row.get("kind") or "person", "purpose": row["purpose"],
                "result": result,
                "senderContact": _sender_contact(db, cfg, row["to_number"])}
        # The other person's words are untrusted, as on incoming calls: flag them against their number.
        scanned = {**data, "from": row["to_number"]}
        annotate(db, cfg, "call.completed", scanned)
        data["flags"], data["riskLevel"] = scanned["flags"], scanned["riskLevel"]
        try:
            enqueue_event(db, cfg, name="call.completed", data=data, source="agentline",
                          provider_event_id=f"oc:{row['id']}:transcript:{row['tries']}", occurred_at=at)
        except Exception:
            log.exception("outgoing call transcript for %s not queued", row["id"])
    if email_ok:
        from .mailer import build_outgoing_call_email, queue
        subject, body = build_outgoing_call_email(cfg, row, contact, result, turns, src)
        queue(db, dedup_key=f"outcall:{row['id']}:{row['tries']}", kind="call.outgoing", to_addr=cfg.call_to,
              subject=subject, body=body)


def next_allowed(cfg: Config, contact: dict | None, at: int) -> int:
    """The first moment from `at` inside calling hours (5-minute steps, at most 3 days ahead)."""
    t = at
    for _ in range(3 * 24 * 12):
        if in_calling_hours(cfg, contact, t):
            return t
        t += 300
    return at


def run_retries(db: Database, cfg: Config) -> int:
    """Place the tries that are due (worker)."""
    now = int(time.time())
    placed = 0
    for r in db.query("SELECT id FROM outgoing_calls WHERE status='retry_wait' AND next_try_at<=? ORDER BY id",
                      (now,)):
        row = get(db, r["id"])
        contact = C.get(db, row["contact_id"], include_archived=True) if row["contact_id"] else None
        quick_stranger = row.get("kind") == "question" and not row["contact_id"]  # never a contact: nothing to check
        if not quick_stranger and (not contact or contact.get("archived_at") or
                                   contact["status"] in ("opt_out", "reject", "drop")):
            if db.execute("UPDATE outgoing_calls SET status='refused', updated_at=? WHERE id=? AND "
                          "status='retry_wait'", (now, row["id"])).rowcount:
                _event(db, cfg, row, "failed", "The contact's status changed; no more tries.")
            continue
        if not in_calling_hours(cfg, contact, now):
            db.execute("UPDATE outgoing_calls SET next_try_at=? WHERE id=? AND status='retry_wait'",
                       (next_allowed(cfg, contact, now), row["id"]))
            continue
        # Claim it so two workers never dial the same try.
        if not db.execute("UPDATE outgoing_calls SET status='approved', updated_at=? WHERE id=? AND "
                          "status='retry_wait'", (now, row["id"])).rowcount:
            continue
        row = get(db, row["id"])
        reasons = []
        if calls_last_day(db, now) >= cfg.call_out_per_day:
            reasons.append("daily_limit")
        if spent_last_day_cents(db, now) + estimate_cents(cfg, row.get("kind") or "person") > \
                int(round(cfg.call_out_daily_cap * 100)):
            reasons.append("spending_cap")
        if _balance_low(cfg) is not None:
            reasons.append("low_balance")
        if reasons:
            _hold(db, cfg, row, contact, reasons)
            _event(db, cfg, get(db, row["id"]), "held", "The next try waits for {owner}'s approval.")
            continue
        try:
            _dial(db, cfg, row, contact, mode="retry")
            placed += 1
        except CallRefused:
            pass
    return placed


def enforce_longest(db: Database, cfg: Config) -> int:
    """Ask AgentLine to end calls past the longest call; ask AgentLine how a call ended when its end webhook
    never came."""
    now = int(time.time())
    limit = cfg.call_out_max_minutes * 60
    shortest = min(cfg.call_out_max_minutes, cfg.quick_call_max_minutes) * 60
    n = 0
    for t in db.query("SELECT t.*, o.kind FROM outgoing_call_tries t JOIN outgoing_calls o ON o.id=t.outgoing_call_id "
                      "WHERE t.status='in_progress' AND t.call_id IS NOT NULL AND t.started_at<?",
                      (now - shortest - 30,)):
        if t["started_at"] >= now - max_minutes(cfg, t) * 60 - 30:
            continue
        status, _, err = agentline_post(cfg, f"/v1/calls/{t['call_id']}/hangup", None)
        db.execute("UPDATE outgoing_call_tries SET status='hangup_sent', error=? WHERE id=? AND status='in_progress'",
                   (None if status and 200 <= status < 300 else (err or str(status))[:255], t["id"]))
        log.info("outgoing call try %s past %s minutes: hang-up requested (%s)", t["id"], max_minutes(cfg, t),
                 status or err)
        n += 1
    for t in db.query("SELECT * FROM outgoing_call_tries WHERE status IN ('in_progress','hangup_sent') AND "
                      "call_id IS NOT NULL AND started_at<?", (now - limit - RECONCILE_AFTER_S,)):
        from .history import HistoryError, agentline_get
        try:
            d = agentline_get(cfg, f"/v1/calls/{t['call_id']}")
        except HistoryError as e:
            log.warning("outgoing call try %s: AgentLine lookup failed: %s", t["id"], e)
            continue
        if not isinstance(d, dict) or str(d.get("status") or "") in ("initiated", "ringing", "in-progress", "queued"):
            continue
        tr = d.get("transcript")
        if isinstance(tr, str):
            try:
                tr = json.loads(tr)
            except ValueError:
                tr = []
        st = str(d.get("status") or "")
        etype = {"completed": "call.completed", "no-answer": "call.no-answer", "busy": "call.busy"}.get(st, "call.failed")
        handle_end(db, cfg, etype, {**d, "call_id": t["call_id"], "transcript": tr})
        n += 1
    return n


# --- return calls: a short note on the number at AgentLine -------------------------------------------------

def _fact_path(cfg: Config) -> str:
    return f"/v1/agents/{cfg.agentline_agent_id}/contact-facts"


def fact_text(cfg: Config, db: Database, row: dict, contact: dict | None) -> str:
    from . import outgoing_scripts as OS
    when = dt.datetime.fromtimestamp(row["created_at"], ZoneInfo(cfg.timezone)).strftime("%a %b %-d")
    owner = OS.owner_first_name(cfg)
    if row.get("kind") == "question":
        text = (f"{cfg.voice_name} called this number on {when} with a quick question for {owner}: {row['purpose']}? "
                f"If they call back about it, carry on with that question.")
        return " ".join(text.split())[:FACT_MAX]
    text = (f"{cfg.voice_name} called this person on {when} for {owner}. Why: {row['purpose']} If they call back "
            f"about it (\"returning your call\", \"I missed a call\"), carry on with that call. Notes: "
            f"{(row['brief'] or '').strip()}")
    return " ".join(text.split())[:FACT_MAX]


def _set_fact(db: Database, cfg: Config, row: dict, contact: dict | None) -> None:
    if cfg.call_out_return_days <= 0:
        return
    from .call_scripts import ScriptError, agentline_call
    try:
        agentline_call(cfg, "PUT", _fact_path(cfg), {"phone_number": row["to_number"], "key": FACT_KEY,
                                                     "value": fact_text(cfg, db, row, contact)})
    except ScriptError as e:
        log.warning("return-call note for outgoing call %s not set: %s", row["id"], e)
        return
    db.execute("UPDATE outgoing_calls SET fact_until=? WHERE id=?",
               (int(time.time()) + cfg.call_out_return_days * 86400, row["id"]))


def clear_facts(db: Database, cfg: Config) -> int:
    """Remove return-call notes whose time is up (unless a newer call to the number keeps one)."""
    from .call_scripts import ScriptError, agentline_call
    now = int(time.time())
    n = 0
    for r in db.query("SELECT id, to_number FROM outgoing_calls WHERE fact_until IS NOT NULL AND fact_until<?", (now,)):
        newer = db.one("SELECT id FROM outgoing_calls WHERE to_number=? AND fact_until>=? AND id<>?",
                       (r["to_number"], now, r["id"]))
        if not newer:
            try:
                agentline_call(cfg, "DELETE", _fact_path(cfg), params={"phone_number": r["to_number"], "key": FACT_KEY})
            except ScriptError as e:
                log.warning("return-call note for %s not removed: %s", r["id"], e)
                continue
        db.execute("UPDATE outgoing_calls SET fact_until=NULL WHERE id=?", (r["id"],))
        n += 1
    return n


def recent_for_dante(db: Database, cfg: Config, number: str | None = None) -> list[dict]:
    """Dante's recent outgoing calls, for a call.question on a possible return call."""
    since = int(time.time()) - max(cfg.call_out_return_days, 1) * 86400
    rows = db.query("SELECT o.*, c.name FROM outgoing_calls o LEFT JOIN contacts c ON c.id=o.contact_id WHERE "
                    "o.created_at>? AND o.tries>0 ORDER BY (o.to_number=?) DESC, o.id DESC LIMIT 5",
                    (since, number or ""))
    return [{"outgoingCallId": r["id"], "kind": r["kind"], "to": r["to_number"], "contactName": r["name"] or r["contact_name"],
             "purpose": r["purpose"], "result": r["result"], "calledAt": _iso(r["created_at"]),
             "sameNumber": bool(number and r["to_number"] == number)} for r in rows]


def _stage_of(row) -> str:
    if row["status"] == "done":
        return {"answered": "completed", "voicemail": "voicemail_left"}.get(row["result"] or "", "no_answer")
    return {"in_call": "in_progress", "retry_wait": "retry_scheduled", "canceled": "cancelled",
            "hangup_sent": "in_progress"}.get(row["status"], row["status"])


def status_for_dante(db: Database, cfg: Config, outgoing_call_id=None) -> dict:
    """check_call: where a call from place_call stands, without waiting for a call.outgoing event."""
    if outgoing_call_id in (None, ""):
        rows = db.query("SELECT * FROM outgoing_calls ORDER BY id DESC LIMIT 5")
    else:
        try:
            oid = int(outgoing_call_id)
        except (TypeError, ValueError):
            raise CallRefused("invalid", "outgoingCallId must be a number") from None
        rows = db.query("SELECT * FROM outgoing_calls WHERE id=?", (oid,))
        if not rows:
            raise CallRefused("invalid", "no call with that outgoingCallId")
    out = []
    for r in rows:
        r = dict(r)
        t = db.one("SELECT call_id, duration_s FROM outgoing_call_tries WHERE outgoing_call_id=? "
                   "ORDER BY try_no DESC LIMIT 1", (r["id"],))
        contact = C.get(db, r["contact_id"], include_archived=True) if r.get("contact_id") else None
        item = {"outgoingCallId": r["id"], "kind": r.get("kind") or "person", "stage": _stage_of(r),
                "result": r["result"], "detail": r.get("result_detail"), "to": r["to_number"],
                "contactName": (contact or {}).get("name") or r.get("contact_name"), "purpose": r["purpose"],
                "tries": r["tries"], "requestedAt": _iso(r["created_at"]),
                "callId": t["call_id"] if t else None, "durationSeconds": t["duration_s"] if t else None}
        if r["status"] == "done" and r["result"] == "answered" and item["callId"]:
            item["transcript"] = "Use get_call with callId for what was said."
        out.append(item)
    return {"calls": out} if outgoing_call_id in (None, "") else out[0]


class HeldCallTimer:
    """Worker job: held-call expiry, retries, the longest call and return-call notes."""

    def __init__(self, cfg: Config, db: Database):
        self.cfg, self.db, self._last = cfg, db, 0.0

    def run_once(self) -> int:
        if time.time() - self._last < 20:
            return 0
        self._last = time.time()
        n = expire_due(self.db, self.cfg)
        for job in (run_retries, enforce_longest, clear_facts):
            try:
                n += job(self.db, self.cfg)
            except Exception:
                log.exception("outgoing call job %s failed", job.__name__)
        return n
