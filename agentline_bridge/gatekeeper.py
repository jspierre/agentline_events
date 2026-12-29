"""Contact status, opt-out keywords, approvals, held messages and outgoing texts (G4).

John's rules (2026-12-12; the table is in docs/FUTURE-GATEWAY-PLAN.md, "G4 design"):
- Status per contact: active | pending | reject | drop | opt_out. Only John changes it (panel or a text
  command from the OWNER number carrying the request's code); Dante never can.
- Opt-out keywords switch the sender to opt_out (contact created if missing) and send a final text.
  Opt-in keywords put a non-active sender in Pending and ask John. Unknown senders are treated like JOIN.
- Pending: texts in are held until approved; Dante's texts out are held too.
- Reject: Dante's texts refused; their texts and calls get the "restricted" reply (with a cooldown).
- Drop: Dante's texts refused; their texts logged only; their calls hung up (best effort).
- OPT OUT: Dante's texts refused; their texts ignored; calls unaffected (John's choice).
- Open booking (John, 2026-12-24, setting scheduling_open): anyone but Drop (blocked) may book. Texts from
  unknown, Pending and Reject senders go to Dante marked "booking only" instead of being held or getting the
  restricted reply (new people still get an approval request), and Dante may reply to them for
  scheduling_open_reply_h hours after they last texted or called (private-detail checks still apply).
Incoming message text is untrusted: it is matched against keyword lists and never interpreted otherwise.
Contact data never goes to the logs (ids and masked numbers only).
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
import urllib.error
import urllib.request

from . import contacts as C
from . import outgoing, send_rules
from .config import Config
from .db import Database
from .logutil import mask_phone

log = logging.getLogger("bridge")
API = "https://api.agentline.cloud"
NO_RETRY = {400, 401, 403, 404, 409, 410, 422}
COMMAND_RE = re.compile(r"^(APPROVED?|ALWAYS|REJECT(?:ED)?|DROP(?:PED)?)\s+(\d{4})$")
AUTO_RE = re.compile(r"^NO\s+(\d{4})$")          # undo an automatic contact (auto_contacts.py)
COMMAND_RESOLUTION = {"APPROVE": "approved", "APPROVED": "approved", "ALWAYS": "always", "REJECT": "reject", "REJECTED": "reject",
                      "DROP": "drop", "DROPPED": "drop"}
POLICY_OUTCOMES = ("forwarded", "held", "join", "opted_out", "ignored_opt_out", "restricted", "dropped",
                   "rate_limited", "flag_held", "loop_paused",
                   "admin_command", "call_hangup")
SYSTEM = "system"


class SendRefused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def keyword(body) -> str:
    """The message as a keyword candidate: punctuation dropped, spaces collapsed, upper case."""
    if not isinstance(body, str) or len(body) > 40:
        return ""
    return " ".join(re.sub(r"[^\w\s]", " ", body).split()).upper()


# --- AgentLine sending ---------------------------------------------------------------

def post_sms(cfg: Config, to: str, body: str) -> tuple[int | None, dict | None, str | None]:
    """POST /v1/messages. Returns (http_status, json, error). Replaced in tests."""
    raw = json.dumps({"agent_id": cfg.agentline_agent_id, "to_number": to, "body": body}).encode()
    req = urllib.request.Request(f"{API}/v1/messages", data=raw, method="POST", headers={
        "Authorization": "Bearer " + cfg.agentline_api_key, "Content-Type": "application/json",
        "User-Agent": "dante-gateway"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read() or b"{}"), None
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read() or b"{}")
        except ValueError:
            detail = None
        return e.code, detail, f"HTTP {e.code}"
    except Exception as e:  # network error, timeout
        return None, None, type(e).__name__


# Characters outside the GSM-7 alphabet force UCS-2 encoding (70 characters a part instead of 160), so a
# short text with one em dash arrives in pieces. These have plain equivalents (John, 2026-12-12).
PLAIN = {"\u2014": "-", "\u2013": "-", "\u2012": "-", "\u2010": "-", "\u2011": "-", "\u2212": "-",
         "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u2032": "'", "\u201c": '"', "\u201d": '"', "\u201e": '"',
         "\u2033": '"', "\u2026": "...", "\u00a0": " ", "\u2009": " ", "\u200a": " ", "\u202f": " ", "\u2007": " ",
         "\u200b": "", "\u2022": "-", "\u00b7": "-", "\u2122": "TM", "\u00ab": '"', "\u00bb": '"'}
GSM7 = set("@\u00a3$\u00a5\u00e8\u00e9\u00f9\u00ec\u00f2\u00c7\n\u00d8\u00f8\r\u00c5\u00e5\u0394_\u03a6\u0393\u039b\u03a9\u03a0\u03a8\u03a3\u0398\u039e\u00c6\u00e6\u00df\u00c9 !\"#\u00a4%&'()*+,-./0123456789:;<=>?"
           "\u00a1ABCDEFGHIJKLMNOPQRSTUVWXYZ\u00c4\u00d6\u00d1\u00dc\u00a7\u00bfabcdefghijklmnopqrstuvwxyz\u00e4\u00f6\u00f1\u00fc\u00e0")
GSM7_EXT = set("^{}\\[~]|\u20ac")  # count as two characters


def plain_text(body: str) -> str:
    return "".join(PLAIN.get(ch, ch) for ch in body)


def segments(body: str) -> int:
    """How many parts a carrier splits this text into."""
    if all(ch in GSM7 or ch in GSM7_EXT for ch in body):
        n = sum(2 if ch in GSM7_EXT else 1 for ch in body)
        return 1 if n <= 160 else -(-n // 153)
    n = sum(2 if ord(ch) > 0xFFFF else 1 for ch in body)  # UTF-16 units
    return 1 if n <= 70 else -(-n // 67)


def _split(body: str, reserve: int, marks_order) -> list[str]:
    parts, rest = [], body.strip()
    while rest:
        if segments(rest + " " * reserve) <= 1:
            parts.append(rest)
            break
        lo, hi = 1, len(rest)
        while lo < hi:  # the longest prefix that still fits one SMS with the "(i/n)" suffix
            mid = (lo + hi + 1) // 2
            if segments(rest[:mid] + " " * reserve) <= 1:
                lo = mid
            else:
                hi = mid - 1
        cut, window = lo, rest[:lo]
        for marks in marks_order:
            best = max((window.rfind(m) + len(m) for m in marks if window.rfind(m) > 0), default=0)
            if best >= lo // 2:
                cut = best
                break
        parts.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    return parts


SENTENCE, CLAUSE, WORD = (". ", "! ", "? ", "\n"), (", ", "; ", ": "), (" ",)


def split_text(body: str, numbered: bool = False) -> list[str]:
    """Split a long text into parts that each fit one SMS, using as few parts as possible and, among those,
    the most natural breaks (sentence, then clause, then word).

    AgentLine sends a long text as several SMS that John's phone shows as separate texts, out of order
    (2026-12-12), so the gateway splits it itself and sends the parts in order ("(1/3)" labels only if the
    sms_number_parts setting is on; John turned them off).
    """
    if segments(body) <= 1:
        return [body]
    for n_guess in range(2, 40):
        reserve = len(f" ({n_guess}/{n_guess})") if numbered else 0
        fewest = len(_split(body, reserve, (WORD,)))
        if fewest > n_guess:
            continue
        for order in ((SENTENCE, CLAUSE, WORD), (CLAUSE, WORD), (WORD,)):
            parts = _split(body, reserve, order)
            if len(parts) == fewest:
                break
        n = len(parts)
        return [f"{p} ({i}/{n})" for i, p in enumerate(parts, 1)] if numbered else parts
    return [body]


def queue_sms(conn, *, dedup_key: str, kind: str, to: str, body: str, contact_id: str | None = None,
              cfg: Config | None = None, status: str = "pending", send_at: int | None = None) -> bool:
    if cfg is not None and kind != "dante":  # the gateway's own texts; Dante's words are sent as written
        body = cfg.name(body)
    if cfg is None or cfg.sms_plain_punctuation:
        body = plain_text(body)
    now = int(time.time())
    if conn.execute("SELECT 1 FROM sms_outbox WHERE dedup_key=?", (dedup_key[:191],)).fetchone():
        return False
    pieces = split_text(body, cfg.sms_number_parts) if (cfg is not None and cfg.sms_split_long) else [body]
    for i, piece in enumerate(pieces, 1):
        key = dedup_key if i == 1 else f"{dedup_key[:180]}#{i}"
        multi = len(pieces) > 1
        conn.execute("INSERT INTO sms_outbox(dedup_key, kind, contact_id, to_number, body, status, attempts, "
                     "next_attempt_at, created_at, group_key, part, parts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (key[:191], kind, contact_id, to, piece, status, 0, send_at or now, now,
                      dedup_key[:191] if multi else None, i if multi else None, len(pieces) if multi else None))
    return True


def _record_result(db: Database, cfg: Config, row, status, detail, error) -> str:
    now = int(time.time())
    attempts = row["attempts"] + 1
    if status is not None and 200 <= status < 300:
        d = detail if isinstance(detail, dict) else {}
        mid = d.get("id") or d.get("message_id")
        seg = d.get("segments")
        cost = d.get("cost")
        db.execute("UPDATE sms_outbox SET status='sent', attempts=?, sent_at=?, provider_message_id=?, http_status=?, "
                   "last_error=NULL, segments=?, cost=? WHERE id=?",
                   (attempts, now, str(mid)[:64] if mid else None, status, seg if isinstance(seg, int) else None,
                    str(cost)[:12] if cost is not None else None, row["id"]))
        log.info("sms %s sent kind=%s to=%s", row["id"], row["kind"], mask_phone(row["to_number"]))
        if row["kind"] == "dante":  # Dante's own texts restart the introduction count; system notices don't
            if row["contact_id"]:
                C.record_conversation(db, [row["contact_id"]], now)
            else:
                C.record_conversation_with(db, row["to_number"], cfg.default_country_code, now)
        return "sent"
    if status == 409:
        # AgentLine blocks every text to a number that texted STOP until it texts START, our own
        # one-time confirmation included (seen live 2026-12-12).
        error = "AgentLine blocks texts to this number since it texted STOP (until it texts START)"
    if status == 409 and row["contact_id"] and row["kind"] != "optout_confirm":
        # AgentLine says the recipient opted out (texted STOP): mirror it on the contact.
        before = C.get(db, row["contact_id"])
        _set_status_quietly(db, row["contact_id"], "opt_out", "agentline")
        if before and before["status"] != "opt_out":
            notify_optout(db, cfg, C.get(db, row["contact_id"]), "(AgentLine refused a text to them because "
                          "they had texted STOP)", f"al:{row['id']}")
    final = status in NO_RETRY or attempts >= cfg.sms_max_attempts
    new = ("failed" if status in NO_RETRY else "dead") if final else "pending"
    db.execute("UPDATE sms_outbox SET status=?, attempts=?, next_attempt_at=?, http_status=?, last_error=? WHERE id=?",
               (new, attempts, now + 60 * attempts * attempts, status, (error or "")[:255], row["id"]))
    (log.info if status == 409 and row["kind"] == "optout_confirm" else log.warning)(
        "sms %s kind=%s to=%s: %s (%s)", row["id"], row["kind"], mask_phone(row["to_number"]), new, error or status)
    return new


def send_outbox_row(db: Database, cfg: Config, row) -> str:
    status, detail, error = post_sms(cfg, row["to_number"], row["body"])
    return _record_result(db, cfg, row, status, detail, error)


def claim(db: Database, row_id: int) -> bool:
    """Take a pending text for sending. Only one process wins, so a text is never sent twice (the
    2026-12-12 duplicate: the worker and send_sms both sent the same row)."""
    return db.execute("UPDATE sms_outbox SET status='sending', next_attempt_at=? WHERE id=? AND status='pending'",
                      (int(time.time()), row_id)).rowcount == 1


class SmsSender:
    """Worker step: send due texts from sms_outbox (system texts and released held texts)."""
    STUCK_AFTER_S = 600  # a 'sending' row this old means its sender died: send it again

    def __init__(self, cfg: Config, db: Database):
        self.cfg, self.db = cfg, db

    def run_once(self, limit: int = 20) -> int:
        if not (self.cfg.agentline_api_key and self.cfg.agentline_agent_id):
            return 0
        now = int(time.time())
        self.db.execute("UPDATE sms_outbox SET status='pending' WHERE status='sending' AND next_attempt_at<?",
                        (now - self.STUCK_AFTER_S,))
        rows = self.db.query("SELECT * FROM sms_outbox WHERE status='pending' AND next_attempt_at<=? "
                             "ORDER BY id LIMIT ?", (now, limit))
        sent = 0
        for row in rows:
            if row["group_key"] and row["part"] > 1:
                prev = self.db.one("SELECT status, sent_at FROM sms_outbox WHERE group_key=? AND part=?",
                                   (row["group_key"], row["part"] - 1))
                if prev and prev["status"] in ("failed", "dead"):
                    self.db.execute("UPDATE sms_outbox SET status='failed', last_error=? WHERE id=?",
                                    ("an earlier part failed", row["id"]))
                    continue
                if not prev or prev["status"] != "sent" or (prev["sent_at"] or 0) > now - self.cfg.sms_part_gap_s:
                    continue  # the part before isn't out yet: keep the order
            if row["kind"] == "dante" and row["contact_id"] and (not row["part"] or row["part"] == 1):
                why = _no_longer_allowed(self.db, self.cfg, row)  # a scheduled text: the contact may have changed since
                if why:
                    self.db.execute("UPDATE sms_outbox SET status='failed', last_error=? WHERE id=? OR "
                                    "(group_key IS NOT NULL AND group_key=?)", (why, row["id"], row["group_key"]))
                    continue
            if claim(self.db, row["id"]):
                send_outbox_row(self.db, self.cfg, row)
                sent += 1
        return sent


def _no_longer_allowed(db: Database, cfg: Config, row) -> str | None:
    if row["attempts"]:
        return None  # a retry of a text already allowed
    c = C.get(db, row["contact_id"])
    from .scheduling import booking_only
    if not c or not c["may_text"] or (c["status"] != "active" and not (
            booking_only(cfg, c) and c["status"] != "opt_out")):
        return "not sent: the contact is no longer allowed to receive texts"
    from .send_rules import paused
    if paused(db, row["to_number"]):
        return "not sent: texts with this number are paused (possible loop)"
    return None


# --- contacts helpers ------------------------------------------------------------------

def notify_optout(db: Database, cfg: Config, contact: dict, how: str, dedup: str) -> None:
    """Email John that someone opted out (setting optout_notify_email; John, 2026-12-12: the person gets no
    confirmation text because AgentLine blocks it, so John wants to know)."""
    if not cfg.optout_notify_email:
        return
    from .mailer import queue as queue_email
    to = cfg.approval_to
    if not (cfg.smtp_configured and to):
        log.warning("opt-out email not sent: email is not set up")
        return
    who = contact["name"]
    number = C.format_phone(contact["phones"][0]["value"]) if contact["phones"] else ""
    if number and number != who:
        who = f"{who} ({number})"
    link = f"{cfg.public_base_url.rstrip('/')}/admin/contacts/{contact['id']}"
    body = (f"{who} opted out {how}.\n\nTheir contact is now OPT OUT: {cfg.assistant_name} can't text them, and their texts are "
            f"ignored. If they text START or JOIN, you'll be asked to approve them again.\n\nContact page:\n{link}\n")
    queue_email(db, dedup_key=f"optout:{dedup}"[:191], kind="optout", to_addr=to, subject="Contact opted out",
                body=body)


def _private_block(cfg, contact, body) -> list[str]:
    """Outgoing checks (outgoing.py): raises SendRefused for 'never send', returns reasons to hold."""
    try:
        return outgoing.check(cfg, contact, body)
    except outgoing.Blocked as e:
        raise SendRefused("private_detail", "this text contains {owner}'s private detail (" + ", ".join(e.labels) +
                          ") that may never be sent to this contact; leave it out") from None


def _set_status_quietly(db, contact_id, status, actor):
    try:
        C.update(db, contact_id, {"status": status}, actor)
    except C.ContactError:
        pass


def contact_for_number(db: Database, cfg: Config, number: str) -> dict | None:
    try:
        found = C.find_by_phone(db, number, cfg.default_country_code)
    except C.ContactError:
        return None
    return sorted(found, key=lambda c: not c["is_owner"])[0] if found else None


def ensure_contact(db: Database, cfg: Config, number: str, status: str, actor: str = SYSTEM,
                   name: str | None = None) -> dict:
    """The contact for `number`, created with `status` if there is none."""
    existing = contact_for_number(db, cfg, number)
    if existing:
        return existing
    e164 = C.normalize_phone(number, cfg.default_country_code)
    try:
        return C.create(db, {"name": (name or C.format_phone(e164))[:120], "phones": [e164], "status": status,
                             "trust_level": "unknown"}, actor if actor != "dante" else SYSTEM,
                        country_code=cfg.default_country_code, introduction_default=cfg.introduction_default,
                        may_call_default=cfg.new_contact_may_call)
    except C.ContactError:
        found = contact_for_number(db, cfg, number)  # created meanwhile by a parallel request
        if found:
            return found
        raise


def _owner_phone(db) -> tuple[dict | None, str | None]:
    own = C.owner(db)
    if not own or not own["phones"]:
        return own, None
    return own, own["phones"][0]["value"]


# --- approvals ---------------------------------------------------------------------------

def open_request(db, contact_id):
    return db.one("SELECT * FROM approval_requests WHERE contact_id=? AND resolved_at IS NULL ORDER BY id DESC",
                  (contact_id,))


def _new_code(db) -> str:
    from . import auto_contacts
    for _ in range(50):
        code = f"{secrets.randbelow(9000) + 1000}"
        if not db.one("SELECT 1 FROM approval_requests WHERE code=? AND resolved_at IS NULL", (code,)) and \
                not db.one("SELECT 1 FROM held_messages WHERE code=? AND released_at IS NULL AND discarded_at IS NULL",
                           (code,)) and \
                not db.one("SELECT 1 FROM outgoing_calls WHERE code=? AND status='held'", (code,)) and \
                not auto_contacts.find_code(db, code):
            return code
    raise RuntimeError("no free approval code")


def request_approval(db: Database, cfg: Config, contact: dict, reason: str, messaged_in: bool,
                     notify: bool = True) -> dict:
    """Open (or reuse) the approval request for a Pending contact and notify John once (unless notify is
    False: the caller tells John itself, as a booking notice does)."""
    req = open_request(db, contact["id"])
    if req:
        if messaged_in and not req["messaged_in"]:
            db.execute("UPDATE approval_requests SET messaged_in=? WHERE id=?", (True, req["id"]))
        return dict(req)
    now = int(time.time())
    code = _new_code(db)
    db.execute("INSERT INTO approval_requests(contact_id, code, reason, messaged_in, created_at) VALUES (?,?,?,?,?)",
               (contact["id"], code, reason, bool(messaged_in), now))
    req = dict(open_request(db, contact["id"]))
    if notify:
        notify_john(db, cfg, req, contact)
    log.info("approval requested contact=%s reason=%s", contact["id"], reason)
    return req


REASON_TEXT = {"join": "asked to join", "inbound": "texted {assistant} for the first time",
               "outbound": "is someone {assistant} wants to text",
               "booking": "booked an appointment with {assistant}"}


def notify_john(db: Database, cfg: Config, req: dict, contact: dict) -> None:
    from .mailer import queue as queue_email
    who = contact["name"]
    number = C.format_phone(contact["phones"][0]["value"]) if contact["phones"] else ""
    if number and number != who:
        who = f"{who} ({number})"
    why = cfg.name(REASON_TEXT.get(req["reason"], "is waiting"))
    code = req["code"]
    link = f"{cfg.public_base_url.rstrip('/')}/admin/contacts/{contact['id']}"
    now = int(time.time())
    texted = False
    if cfg.approval_notify in ("text", "both"):
        own, phone = _owner_phone(db)
        sent_last_hour = db.one("SELECT COUNT(*) c FROM sms_outbox WHERE kind='admin_notice' AND created_at>?",
                                (now - 3600,))["c"]
        if not phone:
            log.warning("approval text not sent: no OWNER contact with a phone number")
        elif sent_last_hour >= cfg.admin_notice_texts_per_hour:
            log.warning("approval text not sent: hourly limit reached")
        else:
            body = (f"{cfg.app_name}: {who} {why}. Reply APPROVED {code}, REJECT {code} or DROP {code}, "
                    f"or use the panel.")
            with db.transaction() as c:
                texted = queue_sms(c, cfg=cfg, dedup_key=f"approval:{req['id']}:notice", kind="admin_notice", to=phone,
                                   body=body, contact_id=own["id"])
            if texted:
                db.execute("UPDATE approval_requests SET notified_text_at=? WHERE id=?", (now, req["id"]))
    if cfg.approval_notify in ("email", "both") or not texted:
        to = cfg.approval_to
        if not (cfg.smtp_configured and to):
            log.warning("approval email not sent: email is not set up")
            return
        held = db.one("SELECT COUNT(*) c FROM held_messages WHERE contact_id=? AND released_at IS NULL "
                      "AND discarded_at IS NULL", (contact["id"],))["c"]
        body = (f"{who} {why}.\n\nStatus: Pending. Held messages: {held}.\n\n"
                f"Approve, reject or drop on the contact page:\n{link}\n\n"
                + (f"Or reply from your phone to the text notice: APPROVED {code}, REJECT {code} or DROP {code}.\n"
                   if texted else ""))
        if queue_email(db, dedup_key=f"approval:{req['id']}", kind="approval", to_addr=to,
                       subject="Contact waiting for approval", body=body):
            db.execute("UPDATE approval_requests SET notified_email_at=? WHERE id=?", (now, req["id"]))


def set_status(db: Database, cfg: Config, contact_id: str, status: str, actor: str) -> dict:
    """Change a contact's status as John (panel or text command) and resolve an open request."""
    if status not in C.STATUSES:
        raise C.ContactError("unknown status")
    before_status = (C.get(db, contact_id, include_archived=True) or {}).get("status")
    contact = C.update(db, contact_id, {"status": status}, actor)
    if contact.get("voice_notes") and before_status != contact["status"]:
        from .call_scripts import sync_contact_notes  # the phone voice sees notes only for Active contacts
        sync_contact_notes(db, cfg, contact)
    req = open_request(db, contact["id"])
    if req and status != "pending":
        _resolve(db, cfg, contact, dict(req), {"active": "approved"}.get(status, status), actor)
    return contact


def _resolve(db, cfg, contact, req, resolution, actor):
    from .delivery import enqueue_event
    now = int(time.time())
    phone = contact["phones"][0]["value"] if contact["phones"] else None
    with db.transaction() as c:
        n = c.execute("UPDATE approval_requests SET resolved_at=?, resolution=?, resolved_by=? WHERE id=? "
                      "AND resolved_at IS NULL", (now, resolution, actor, req["id"])).rowcount
        if not n:
            return
        # Flagged messages (G5) wait for John's own review, not for the approval.
        held = c.execute("SELECT * FROM held_messages WHERE contact_id=? AND released_at IS NULL AND "
                         "discarded_at IS NULL AND reason IS NULL ORDER BY id", (contact["id"],)).fetchall()
        if resolution != "approved":
            c.execute("UPDATE held_messages SET discarded_at=?, outcome=? WHERE contact_id=? AND released_at IS NULL "
                      "AND discarded_at IS NULL", (now, resolution, contact["id"]))
        notice = {"approved": cfg.msg_approved, "reject": cfg.msg_rejected, "drop": cfg.msg_dropped}.get(resolution)
        if notice and req["messaged_in"] and phone:
            kind = {"approved": "approved", "reject": "rejected", "drop": "dropped"}[resolution]
            queue_sms(c, cfg=cfg, dedup_key=f"approval:{req['id']}:{resolution}", kind=kind, to=phone, body=notice,
                      contact_id=contact["id"])
    if resolution == "approved":
        if cfg.trust_raise_on_approve and contact["trust_level"] == "unknown":
            try:
                C.update(db, contact["id"], {"trust_level": "normal"}, actor if actor.startswith("admin:")
                         else "admin:" + actor)
                contact = C.get(db, contact["id"])
            except C.ContactError:
                pass
        for h in held:
            p = json.loads(h["payload_json"])
            if h["direction"] == "in":
                data = dict(p["data"], heldForApproval=True,
                            senderContact=C.sender_annotation(db, p["data"].get("from"), cfg.default_country_code))
                enqueue_event(db, cfg, name=p["name"], data=data, source="agentline",
                              provider_event_id=h["provider_event_id"], occurred_at=p["occurred"])
                outcome = "delivered"
            else:
                # The outgoing checks still apply: approving a contact isn't approving every text to them.
                try:
                    why = outgoing.check(cfg, contact, p["body"])
                except outgoing.Blocked:
                    why, outcome = None, "blocked"
                if why:
                    outgoing.hold_text(db, cfg, contact, p["to"], p["body"], why)
                    outcome = "held_for_review"
                elif why is not None:
                    with db.transaction() as c:
                        queue_sms(c, cfg=cfg, dedup_key=f"held:{h['id']}", kind="dante", to=p["to"], body=p["body"],
                                  contact_id=contact["id"])
                    outcome = "queued"
            db.execute("UPDATE held_messages SET released_at=?, outcome=? WHERE id=?", (now, outcome, h["id"]))
    log.info("approval %s for contact=%s by %s (held: %d)", resolution, contact["id"], actor, len(held))


def _hold(db, contact, direction, payload, provider_event_id=None):
    if provider_event_id and db.one("SELECT 1 FROM held_messages WHERE provider_event_id=?", (provider_event_id,)):
        return
    db.execute("INSERT INTO held_messages(contact_id, direction, provider_event_id, payload_json, created_at) "
               "VALUES (?,?,?,?,?)", (contact["id"], direction, provider_event_id, json.dumps(payload),
                                      int(time.time())))


def _restricted_reply(db, cfg, contact, number, key):
    since = int(time.time()) - cfg.restricted_reply_cooldown_h * 3600
    if db.one("SELECT 1 FROM sms_outbox WHERE to_number=? AND kind='restricted' AND created_at>?", (number, since)):
        return
    with db.transaction() as c:
        queue_sms(c, cfg=cfg, dedup_key=f"restricted:{key}", kind="restricted", to=number, body=cfg.msg_restricted,
                  contact_id=contact["id"] if contact else None)


# --- incoming ---------------------------------------------------------------------------------

def inbound_sms(db: Database, cfg: Config, *, name: str, data: dict, eid: str, occurred: str) -> str:
    """Apply John's rules to an incoming text. Returns the outcome; only "forwarded" goes to Dante."""
    frm = data.get("from") or ""
    try:
        number = C.normalize_phone(frm, cfg.default_country_code)
    except C.ContactError:
        return "forwarded"  # short codes and odd senders: no contact rules apply
    kw = keyword(data.get("body"))
    own, owner_phone = _owner_phone(db)

    # 1. John's text commands: "APPROVED 1234" from the OWNER number.
    m = COMMAND_RE.match(kw)
    if m and owner_phone == number and cfg.approval_notify in ("text", "both"):
        resolution, code = COMMAND_RESOLUTION[m.group(1)], m.group(2)
        req = db.one("SELECT * FROM approval_requests WHERE code=? AND resolved_at IS NULL", (code,))
        target = C.get(db, req["contact_id"]) if req else None
        held_text = None if target else outgoing.open_held_text(db, code)
        from . import outgoing_calls
        held_call = None if (target or held_text) else outgoing_calls.open_held(db, code)
        if resolution == "always" and (target or held_text):  # ALWAYS is for calls only: change nothing
            reply = f"ALWAYS works only for calls. Reply APPROVED {code} to approve this one."
        elif target:
            set_status(db, cfg, target["id"], {"approved": "active"}.get(resolution, resolution), "owner-text")
            reply = f"Done: {target['name']} is now {C.STATUS_LABELS[{'approved': 'active'}.get(resolution, resolution)]}."
        elif held_text:
            if resolution == "approved":
                outgoing.approve_text(db, cfg, held_text["id"], "owner-text")
                reply = f"Done: {cfg.assistant_name}'s text is on its way."
            else:
                outgoing.cancel_text(db, held_text["id"], "owner-text")
                reply = f"Done: {cfg.assistant_name}'s text was cancelled."
            target = True
        elif held_call:
            if resolution in ("approved", "always"):
                done = outgoing_calls.approve(db, cfg, held_call["id"], "owner-text", always=resolution == "always")
                reply = (f"Done: {cfg.voice_name} is calling now." if done and done["status"] in ("in_call", "dialling")
                         else f"Approved, but the call couldn't be placed ({(done or {}).get('status', 'already handled')}).")
                if resolution == "always":
                    who = C.get(db, done["contact_id"]) if done and done["contact_id"] else None
                    if who and who["status"] == "active" and who["may_call"]:
                        reply += (f" From now on {cfg.assistant_name} may call {'and text ' if who['may_text'] else ''}"
                                  f"{who['name']} without asking, inside your hours and limits.")
                    elif done and done["status"] != "refused":
                        reply += " This number isn't a contact, so later calls follow the usual rules."
            else:
                outgoing_calls.decline(db, cfg, held_call["id"], "owner-text")
                reply = f"Done: the call was declined and {cfg.assistant_name} has been told."
            target = True
        else:
            reply = f"Nothing is waiting with code {code}."
        with db.transaction() as c:
            queue_sms(c, cfg=cfg, dedup_key=f"{eid}:admin_reply", kind="admin_reply", to=owner_phone, body=reply,
                      contact_id=own["id"])
        log.info("owner text command %s code matched=%s", resolution, bool(target))
        return "admin_command"

    if owner_phone == number and cfg.approval_notify in ("text", "both"):
        from . import auto_contacts
        m = AUTO_RE.match(kw)
        grant = auto_contacts.find_code(db, m.group(1)) if m else None   # an unknown code is an ordinary message
        if grant or kw == "AUTO OFF":
            reply = auto_contacts.undo(db, cfg, grant) if grant else auto_contacts.switch_off(db, cfg)
            with db.transaction() as c:
                queue_sms(c, cfg=cfg, dedup_key=f"{eid}:admin_reply", kind="admin_reply", to=owner_phone, body=reply,
                          contact_id=own["id"])
            log.info("owner text command: automatic contacts %s", "undo" if grant else "off")
            return "admin_command"

    contact = contact_for_number(db, cfg, number)

    # 2. Opt-out keywords: always honoured.
    if kw and kw in cfg.optout_keywords:
        was = contact["status"] if contact else None
        if contact:
            set_status(db, cfg, contact["id"], "opt_out", SYSTEM)
        else:
            contact = ensure_contact(db, cfg, number, "opt_out")
        with db.transaction() as c:
            queue_sms(c, cfg=cfg, dedup_key=f"{eid}:optout", kind="optout_confirm", to=number, body=cfg.msg_optout_confirm,
                      contact_id=contact["id"])
        if was != "opt_out":
            notify_optout(db, cfg, C.get(db, contact["id"]), f'by texting "{kw}"', eid)
        log.info("opt-out keyword from %s: contact=%s now opt_out", mask_phone(number), contact["id"])
        return "opted_out"

    status = contact["status"] if contact else None

    # 3. Opt-in keywords from anyone not Active.
    if kw and kw in cfg.optin_keywords and status != "active":
        if status in (None, "opt_out", "pending"):
            if contact is None:
                contact = ensure_contact(db, cfg, number, "pending")
            elif status != "pending":
                contact = C.update(db, contact["id"], {"status": "pending"}, SYSTEM)
            request_approval(db, cfg, contact, "join", messaged_in=True)
            return "join"
        if status == "reject":
            _restricted_reply(db, cfg, contact, number, eid)
            return "restricted"
        return "dropped"

    # 4. Everything else, by status.
    if status == "active":
        return "forwarded"
    from .scheduling import open_to
    if status in (None, "pending", "reject") and open_to(cfg, contact):
        # Open booking: Dante gets it marked "booking only" (agentline.py); John still decides who they are.
        if contact is None:
            contact = ensure_contact(db, cfg, number, "pending")
        if contact["status"] == "pending":
            request_approval(db, cfg, contact, "inbound", messaged_in=True)
        return "forwarded"
    if status in (None, "pending"):
        if contact is None:
            contact = ensure_contact(db, cfg, number, "pending")
        _hold(db, contact, "in", {"name": name, "data": data, "occurred": occurred}, eid)
        request_approval(db, cfg, contact, "inbound", messaged_in=True)
        return "held"
    if status == "opt_out":
        return "ignored_opt_out"
    if status == "reject":
        _restricted_reply(db, cfg, contact, number, eid)
        return "restricted"
    return "dropped"


def inbound_call(db: Database, cfg: Config, *, etype: str, data: dict, eid: str) -> str:
    """Calls: Reject gets the restricted text, Drop is hung up; everyone else follows call routing."""
    if (data.get("direction") or "inbound").lower() != "inbound":
        return "forwarded"
    try:
        number = C.normalize_phone(data.get("from") or "", cfg.default_country_code)
    except C.ContactError:
        return "forwarded"
    contact = contact_for_number(db, cfg, number)
    status = contact["status"] if contact else None
    from .scheduling import open_to
    if status == "reject" and not open_to(cfg, contact):  # open booking: they may call to book
        _restricted_reply(db, cfg, contact, number, eid)
        return "restricted"
    if status == "drop":
        if etype == "call.received" and data.get("callId"):
            from .call_policy import hang_up_async
            hang_up_async(cfg, db, data["callId"], number)
            return "call_hangup"
        return "dropped"
    return "forwarded"


# --- Dante's send_sms -----------------------------------------------------------------------------

def dante_send(db: Database, cfg: Config, *, to: str | None, contact_id: str | None, body, name=None) -> dict:
    if not isinstance(body, str) or not body.strip():
        raise SendRefused("invalid", "body is empty")
    body = body.strip()
    if len(body) > 1600:
        raise SendRefused("invalid", "body is longer than 1600 characters")
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in body):
        raise SendRefused("invalid", "body contains control characters")
    if not (cfg.agentline_api_key and cfg.agentline_agent_id):
        raise SendRefused("unavailable", "texting is not set up on the gateway")
    short = send_rules.shorteners(body)
    if short:
        raise SendRefused("link_shortener", f"link shorteners aren't allowed ({', '.join(short)}); AgentLine "
                                            "refuses them. Use the full link.")
    contact = None
    if contact_id:
        contact = C.get(db, str(contact_id))
        if not contact:
            raise SendRefused("no_contact", "no such contact")
        numbers = [p["value"] for p in contact["phones"]]
        if to:
            number = C.normalize_phone(to, cfg.default_country_code)
            if number not in numbers:
                raise SendRefused("invalid", "that number isn't on this contact")
        elif numbers:
            number = numbers[0]
        else:
            raise SendRefused("invalid", "this contact has no phone number")
    else:
        if not to:
            raise SendRefused("invalid", "give to (a phone number) or contact_id")
        try:
            number = C.normalize_phone(to, cfg.default_country_code)
        except C.ContactError as e:
            raise SendRefused("invalid", str(e)) from None
        contact = contact_for_number(db, cfg, number)
    now = int(time.time())
    if db.one("SELECT COUNT(*) c FROM sms_outbox WHERE kind='dante' AND created_at>?",
              (now - 3600,))["c"] >= cfg.sms_sends_per_hour:
        raise SendRefused("rate_limited", "hourly text limit reached; try later")
    status = contact["status"] if contact else None
    from .scheduling import may_reply
    booking_reply = may_reply(db, cfg, contact, number)
    from . import auto_contacts
    if auto_contacts.enabled(cfg) and not booking_reply and (
            status in (None, "pending") or (status == "active" and contact["may_text"] and
                                            contact["trust_level"] == "unknown")):
        # "Never send" details are refused before anyone is added
        _private_block(cfg, contact or {"trust_level": "unknown"}, body)
        contact, _ = auto_contacts.allow(db, cfg, contact, number=number, name=name)
        status = contact["status"] if contact else None
    if status in (None, "pending") and not booking_reply:
        if contact is not None:
            _private_block(cfg, contact, body)
        if contact is None:
            contact = ensure_contact(db, cfg, number, "pending", actor="dante", name=name)
        _hold(db, contact, "out", {"to": number, "body": body})
        request_approval(db, cfg, contact, "outbound", messaged_in=False)
        log.info("dante text held for approval contact=%s", contact["id"])
        return {"status": "held", "contactId": contact["id"],
                "detail": "This recipient isn't approved yet. The text is held and {owner} has been asked; it is "
                          "sent automatically if {owner} approves."}
    if status == "opt_out":
        raise SendRefused("opted_out", "this contact opted out (STOP); texts to them are blocked")
    if status == "drop" or (status == "reject" and not booking_reply):
        raise SendRefused("contact_not_allowed", "this contact is not allowed")
    if not contact["may_text"]:
        raise SendRefused("not_permitted", "{owner} hasn't allowed texting this contact")
    try:
        send_rules.check_refusals(db, cfg, contact, number)
    except send_rules.Refused as e:
        raise SendRefused(e.code, str(e)) from None
    why = _private_block(cfg, contact, body)
    if booking_reply:  # open booking: replying to someone who just got in touch isn't held for their trust level
        why = [w for w in why if not w.startswith("goes to a contact with")]
    from . import money
    if not contact["is_owner"] and money.mentions(db, cfg, body):
        why.append("mentions money")
    if why:
        outgoing.hold_text(db, cfg, contact, number, body, why)
        return {"status": "held", "contactId": contact["id"],
                "detail": "Held for {owner}'s approval because it " + "; ".join(why) + ". It is sent automatically "
                          "if {owner} approves. Don't resend it."}
    later = send_rules.quiet_delay(db, cfg, contact, number)
    if later is not None:
        with db.transaction() as c:
            queue_sms(c, cfg=cfg, dedup_key="dante:" + secrets.token_hex(8), kind="dante", to=number, body=body,
                      contact_id=contact["id"], send_at=int(later.timestamp()))
        log.info("dante text scheduled for the end of quiet hours contact=%s", contact["id"])
        return {"status": "scheduled", "contactId": contact["id"], "sendAt": later.isoformat(timespec="minutes"),
                "detail": f"It's quiet hours for {{owner}}'s contacts, so the text is scheduled for "
                          f"{later.strftime('%-I:%M %p').lower()} ({cfg.timezone}). Don't resend it. If it's urgent, "
                          "tell {owner}."}
    if booking_reply:
        log.info("dante text to a booking-only contact=%s (open booking)", contact["id"])
    with db.transaction() as c:
        key = "dante:" + secrets.token_hex(8)
        # Inserted already claimed ("sending"): this call sends it; the worker only retries it if this fails.
        queue_sms(c, cfg=cfg, dedup_key=key, kind="dante", to=number, body=body, contact_id=contact["id"],
                  status="sending")
        rows = c.execute("SELECT * FROM sms_outbox WHERE dedup_key=? OR group_key=? ORDER BY id",
                         (key, key)).fetchall()
    ids = [r["id"] for r in rows]
    for i, row in enumerate(rows):
        if i:
            time.sleep(cfg.sms_part_gap_s)  # the carrier keeps the order more reliably with a gap
        outcome = send_outbox_row(db, cfg, row)
        if outcome != "sent":
            rest = ids[i + 1:]
            if rest:  # the worker continues in order (pending) or gives up (failed)
                new = "pending" if outcome == "pending" else "failed"
                db.execute(f"UPDATE sms_outbox SET status=?, last_error=? WHERE id IN ({','.join('?' * len(rest))})",
                           (new, None if new == "pending" else "an earlier part failed", *rest))
            break
    row = db.one("SELECT * FROM sms_outbox WHERE id=?", (row["id"],))
    if outcome == "sent":
        first = db.one("SELECT provider_message_id FROM sms_outbox WHERE id=?", (ids[0],))
        out = {"status": "sent", "contactId": contact["id"], "messageId": first["provider_message_id"],
               "parts": len(rows)}
        if len(rows) > 1:
            out["note"] = (f"Long text: sent as {len(rows)} separate texts, in order. Shorter texts "
                           "(under 160 plain characters) go as one.")
        return out
    if i > 0:
        return {"status": "partly_sent" if outcome == "failed" else "queued", "contactId": contact["id"],
                "parts": len(rows), "sentParts": i,
                "detail": "Some parts went out; the gateway retries the rest in order." if outcome == "pending"
                else "Some parts went out, then AgentLine refused one; the rest were not sent."}
    if outcome == "pending":
        return {"status": "queued", "contactId": contact["id"],
                "detail": "AgentLine didn't answer; the gateway will retry."}
    if row["http_status"] == 409:
        raise SendRefused("opted_out", "AgentLine reports this number opted out (STOP)")
    if row["http_status"] == 403:
        raise SendRefused("rejected_by_carrier_review",
                          "AgentLine refused the text (content rules: no ads, link shorteners, prohibited topics). "
                          "Reword it rather than retry.")
    raise SendRefused("send_failed", f"AgentLine refused the text ({row['last_error'] or row['http_status']})")
