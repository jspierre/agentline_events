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
- An approved call is that one call only: it doesn't turn "may call" on.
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


def estimate_cents(cfg: Config) -> int:
    """The most one try could cost: the longest call at AgentLine's price (first minute charged in full)."""
    return int(math.ceil(max(1, cfg.call_out_max_minutes) * cfg.call_out_rate * 100))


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
    """POST to AgentLine. Returns (http status, json body, error). Replaced in tests."""
    req = urllib.request.Request(API + path, data=json.dumps(payload or {}).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + cfg.agentline_api_key,
                                          "Content-Type": "application/json", "User-Agent": "dante-gateway"})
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

def place_call(db: Database, cfg: Config, *, contact_id=None, to=None, purpose=None, brief=None, language=None,
               name=None) -> dict:
    if not cfg.outgoing_calls_enabled:
        raise CallRefused("disabled", "John hasn't switched outgoing calls on")
    if not (cfg.agentline_api_key and cfg.agentline_agent_id):
        raise CallRefused("unavailable", "calling is not set up on the gateway")
    purpose = _clean_text(purpose, "purpose", PURPOSE_MAX, True, one_line=True)
    brief = _clean_text(brief, "brief", BRIEF_MAX, False)
    name = _clean_text(name, "name", NAME_MAX, False, one_line=True) or None
    if language is not None and language != "":
        if not isinstance(language, str) or not LANG_RE.match(language):
            raise CallRefused("invalid", "language must be a locale such as es-419 or fr-FR")
    else:
        language = None

    contact, number = _resolve(db, cfg, contact_id, to)
    if contact:
        if contact["status"] == "opt_out":
            raise CallRefused("opted_out", "this contact opted out; John never has them called")
        if contact["status"] in ("reject", "drop"):
            raise CallRefused("contact_not_allowed", "this contact is not allowed")
    from . import outgoing
    try:
        private = outgoing.check(cfg, contact or {"trust_level": "unknown"}, purpose + "\n" + brief)
    except outgoing.Blocked as e:
        raise CallRefused("private_detail", "your purpose or brief contains John's private detail (" +
                          ", ".join(e.labels) + ") that may never go to this person; leave it out") from None
    now = int(time.time())
    busy = db.one("SELECT id, status FROM outgoing_calls WHERE to_number=? AND (status IN ('held','approved') OR "
                  "(status IN ('dialling','in_call') AND updated_at>?)) ORDER BY id DESC",
                  (number, now - (cfg.call_out_max_minutes + 5) * 60))
    if busy:
        raise CallRefused("already_requested", f"a call to this number is already {busy['status']} "
                                               f"(outgoingCallId {busy['id']}); don't ask again")

    reasons = []
    if not contact:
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
    if spent_last_day_cents(db, now) + estimate_cents(cfg) > int(round(cfg.call_out_daily_cap * 100)):
        reasons.append("spending_cap")
    if _balance_low(cfg) is not None:
        reasons.append("low_balance")

    with db.transaction() as c:
        c.execute("INSERT INTO outgoing_calls(contact_id, to_number, contact_name, purpose, brief, language, status, "
                  "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                  (contact["id"] if contact else None, number, name if not contact else None, purpose, brief or None,
                   language, "held" if reasons else "approved", now, now))
        oc_id = c.execute("SELECT MAX(id) m FROM outgoing_calls WHERE to_number=? AND created_at=?",
                          (number, now)).fetchone()["m"]
    from .auth import audit
    audit(db, "dante", "outgoing_call.request", {"id": oc_id, "contact_id": contact["id"] if contact else None,
                                                 "held": reasons})
    row = get(db, oc_id)
    if reasons:
        return _hold(db, cfg, row, contact, reasons)
    return _dial(db, cfg, row, contact, approved_by=None)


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
    log.info("outgoing call %s held for John: %s", row["id"], ",".join(reasons))
    return {"status": "held", "outgoingCallId": row["id"], "contactId": row["contact_id"], "holdReasons": why,
            "detail": "Held for John's approval because " + "; ".join(why) + ". If he approves, the call is placed "
                      "at once and you get a call.outgoing event; if he declines or doesn't answer within "
                      f"{cfg.call_out_hold_expiry_h} hours, you get one too. Don't ask again meanwhile."}


def _who(row: dict, contact: dict | None) -> str:
    name = (contact or {}).get("name") or row.get("contact_name")
    return f"{name} ({C.format_phone(row['to_number'])})" if name else C.format_phone(row["to_number"])


def _notify(db: Database, cfg: Config, row: dict, contact: dict | None, why: list[str]) -> None:
    from .gatekeeper import _owner_phone, queue_sms
    from .mailer import queue as queue_email
    code, now = row["code"], int(time.time())
    funds = any(r in FUNDS for r in (row.get("hold_reasons") or "").split(","))
    topup = f" Add funds first: {cfg.agentline_dashboard_url}" if funds and cfg.agentline_dashboard_url else ""
    who = _who(row, contact)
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
                                        f"call now or REJECT {code} to decline.")
    if cfg.approval_notify in ("email", "both") or not texted:
        to = cfg.approval_email_to or cfg.call_email_to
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
                         + (f"\nOr reply to the text notice: APPROVED {code} or REJECT {code}.\n" if texted else "")
                         + f"\nIf nobody decides within {cfg.call_out_hold_expiry_h} hours, the request expires.\n")


def open_held(db: Database, code: str) -> dict | None:
    r = db.one("SELECT * FROM outgoing_calls WHERE code=? AND status='held'", (code,))
    return dict(r) if r else None


def approve(db: Database, cfg: Config, oc_id: int, actor: str) -> dict | None:
    """John approved: add a bare number to contacts and dial now, whatever the hours or limits."""
    now = int(time.time())
    n = db.execute("UPDATE outgoing_calls SET status='approved', decided_at=?, decided_by=?, updated_at=? "
                   "WHERE id=? AND status='held'", (now, actor[:80], now, oc_id)).rowcount
    if not n:
        return None
    row = get(db, oc_id)
    contact = C.get(db, row["contact_id"]) if row["contact_id"] else None
    if not contact:
        from .gatekeeper import SYSTEM, contact_for_number, ensure_contact
        contact = contact_for_number(db, cfg, row["to_number"]) or ensure_contact(
            db, cfg, row["to_number"], "active", actor=SYSTEM, name=row["contact_name"])
        db.execute("UPDATE outgoing_calls SET contact_id=? WHERE id=?", (contact["id"], oc_id))
        row = get(db, oc_id)
    from .auth import audit
    audit(db, actor.replace("admin:", ""), "outgoing_call.approve", {"id": oc_id})
    if contact["status"] in ("opt_out", "reject", "drop"):  # changed while it waited
        _finish(db, row, "refused")
        _event(db, cfg, row, "failed", "the contact's status changed while the call waited; not called")
        return get(db, oc_id)
    _dial(db, cfg, row, contact, approved_by=actor)
    return get(db, oc_id)


def decline(db: Database, cfg: Config, oc_id: int, actor: str) -> bool:
    now = int(time.time())
    n = db.execute("UPDATE outgoing_calls SET status='declined', decided_at=?, decided_by=?, updated_at=? "
                   "WHERE id=? AND status='held'", (now, actor[:80], now, oc_id)).rowcount
    if n:
        from .auth import audit
        audit(db, actor.replace("admin:", ""), "outgoing_call.decline", {"id": oc_id})
        _event(db, cfg, get(db, oc_id), "declined", "John declined this call. Don't ask again unless he tells you to.")
    return bool(n)


def cancel(db: Database, cfg: Config, oc_id, actor: str = "dante") -> dict:
    """Dante withdraws a call: a held one is cancelled; a call in progress gets a (best effort) hang-up."""
    row = get(db, oc_id)
    if not row:
        raise CallRefused("not_found", "no such outgoing call")
    now = int(time.time())
    if row["status"] in OPEN:
        n = db.execute("UPDATE outgoing_calls SET status='canceled', updated_at=? WHERE id=? AND status IN "
                       "('held','approved')", (now, row["id"])).rowcount
        if n:
            log.info("outgoing call %s cancelled by %s", row["id"], actor)
            return {"status": "cancelled", "outgoingCallId": row["id"], "detail": "It won't be placed."}
        row = get(db, oc_id)
    if row["status"] in ("dialling", "in_call"):
        t = db.one("SELECT call_id FROM outgoing_call_tries WHERE outgoing_call_id=? AND call_id IS NOT NULL "
                   "ORDER BY try_no DESC", (row["id"],))
        if t:
            status, _, err = agentline_post(cfg, f"/v1/calls/{t['call_id']}/hangup", {})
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
                   f"John didn't decide within {cfg.call_out_hold_expiry_h} hours, so the request lapsed.")
    return n


# --- dialling ---------------------------------------------------------------------------------------------

def _finish(db: Database, row: dict, status: str) -> None:
    db.execute("UPDATE outgoing_calls SET status=?, updated_at=? WHERE id=?", (status, int(time.time()), row["id"]))


def _dial(db: Database, cfg: Config, row: dict, contact: dict, approved_by: str | None) -> dict:
    from . import outgoing_scripts as OS
    script = OS.current(db)
    prompt = OS.render(cfg, db, script, contact, row["purpose"], row["brief"] or "(no further notes)",
                       voice_notes=(contact or {}).get("voice_notes"))
    payload = {"agent_id": cfg.agentline_agent_id, "to_number": row["to_number"], "system_prompt": prompt,
               "initial_greeting": OS.opening_words(cfg, db, contact), "stay_on_line": False}
    if row["language"]:
        payload["speech_language"] = row["language"]
    now = int(time.time())
    try_no = row["tries"] + 1
    with db.transaction() as c:
        c.execute("UPDATE outgoing_calls SET status='dialling', tries=?, script_version=?, updated_at=? WHERE id=?",
                  (try_no, script["version"], now, row["id"]))
        c.execute("INSERT INTO outgoing_call_tries(outgoing_call_id, try_no, started_at, status, cost_cents) "
                  "VALUES (?,?,?,?,?)", (row["id"], try_no, now, "dialling", estimate_cents(cfg)))
    status, body, err = agentline_post(cfg, "/v1/calls", payload)
    call_id = body.get("id") if isinstance(body, dict) and isinstance(body.get("id"), str) else None
    ok = status is not None and 200 <= status < 300 and call_id
    with db.transaction() as c:
        c.execute("UPDATE outgoing_call_tries SET status=?, call_id=?, http_status=?, error=?, cost_cents=? "
                  "WHERE outgoing_call_id=? AND try_no=?",
                  ("in_progress" if ok else "failed", call_id, status, None if ok else (err or "no call id")[:255],
                   estimate_cents(cfg) if ok else 0, row["id"], try_no))
        c.execute("UPDATE outgoing_calls SET status=?, updated_at=? WHERE id=?",
                  ("in_call" if ok else "failed", int(time.time()), row["id"]))
    who = _who(row, contact)
    if ok:
        log.info("outgoing call %s dialled to=%s call=%s", row["id"], mask_phone(row["to_number"]), call_id)
        detail = f"{cfg.voice_name} is calling {who} now."
        if approved_by:
            _event(db, cfg, get(db, row["id"]), "approved", "John approved it. " + detail, call_id=call_id)
        return {"status": "dialling", "outgoingCallId": row["id"], "callId": call_id, "contactId": contact["id"],
                "detail": detail + " The transcript arrives as a call.completed event when the call ends. Don't "
                                   "call again to check."}
    log.warning("outgoing call %s not placed: %s", row["id"], status or err)
    if status == 402 and not approved_by:  # AgentLine: balance too low. Ask John to add funds and approve.
        db.execute("UPDATE outgoing_calls SET status='held', updated_at=? WHERE id=?", (int(time.time()), row["id"]))
        db.execute("DELETE FROM outgoing_call_tries WHERE outgoing_call_id=? AND try_no=?", (row["id"], try_no))
        db.execute("UPDATE outgoing_calls SET tries=? WHERE id=?", (row["tries"], row["id"]))
        return _hold(db, cfg, get(db, row["id"]), contact, ["low_balance"])
    reason = ("AgentLine's balance is too low; John needs to add funds" if status == 402 else
              f"AgentLine didn't place it ({err or status})")
    if approved_by:
        _event(db, cfg, get(db, row["id"]), "failed", f"John approved it, but {reason}.")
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


def _event(db: Database, cfg: Config, row: dict, stage: str, detail: str, call_id: str | None = None) -> None:
    from .delivery import enqueue_event
    contact = C.get(db, row["contact_id"], include_archived=True) if row.get("contact_id") else None
    at = _iso(int(time.time()))
    data = {"outgoingCallId": row["id"], "stage": stage, "to": row["to_number"],
            "contactId": row.get("contact_id"), "contactName": (contact or {}).get("name") or row.get("contact_name"),
            "purpose": row["purpose"], "holdReasons": reasons_text(cfg, row, db) if stage == "held" else [],
            "callId": call_id, "detail": detail, "at": at, "synthetic": False}
    try:
        enqueue_event(db, cfg, name=EVENT_NAME, data=data, source="gateway",
                      provider_event_id=f"oc:{row['id']}:{stage}:{row['tries']}", occurred_at=at)
    except Exception:
        log.exception("call.outgoing event for %s not queued", row["id"])


class HeldCallTimer:
    """Worker job: expires held calls John didn't answer in time."""

    def __init__(self, cfg: Config, db: Database):
        self.cfg, self.db, self._last = cfg, db, 0.0

    def run_once(self) -> int:
        if time.time() - self._last < 30:
            return 0
        self._last = time.time()
        return expire_due(self.db, self.cfg)
