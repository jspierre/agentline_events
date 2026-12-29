"""The client side of the CRM (v0.34.0): dated notes, follow-ups with a morning reminder, the activity list and
merging two entries for one person.

Activity keeps one line per call, text and appointment for good ("Called, no answer"). The words themselves (texts,
transcripts, what a call was about) go after the time the owner chose (conversation_keep_days, 3 years at first); the
list shows them only while they are there. crm_calls holds each call whole, whoever the call was routed to; the copy
made for the assistant (events) is cut after some length and doesn't exist for calls that only the owner is told about.

The assistant may add notes and follow-ups, marked as its own. It can't change or delete notes, or merge people.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import contacts as C
from . import tidy
from .config import Config
from .db import Database

log = logging.getLogger("bridge")
NOTE_MAX, WHAT_MAX = 4000, 200
NOTES_PER_PERSON, OPEN_PER_PERSON = 2000, 50
SYNC_EVERY_S, REMIND_EVERY_S = 15, 60
OVERLAP_S = 2 * 86400


def local_now(cfg: Config) -> datetime:
    return datetime.now(ZoneInfo(cfg.timezone))


def today(cfg: Config) -> date:
    return local_now(cfg).date()


def _someone(db: Database, contact_id) -> dict:
    c = C.get(db, str(contact_id or ""))
    if not c:
        raise C.ContactError("no such contact")
    return c


# --- notes --------------------------------------------------------------------------------------------------

def add_note(db: Database, contact_id, body, actor: str) -> dict:
    c = _someone(db, contact_id)
    body = C._clean_text(body, "note", NOTE_MAX, multiline=True)
    if not body:
        raise C.ContactError("the note is empty")
    now = int(time.time())
    with db.transaction() as t:
        if t.execute("SELECT COUNT(*) n FROM crm_notes WHERE contact_id=?", (c["id"],)).fetchone()["n"] >= NOTES_PER_PERSON:
            raise C.ContactError("this person has too many notes")
        t.execute("INSERT INTO crm_notes(contact_id, body, pinned, created_at, created_by, updated_at) VALUES "
                  "(?,?,?,?,?,?)", (c["id"], body, False, now, actor, now))
        nid = t.execute("SELECT MAX(id) m FROM crm_notes WHERE contact_id=?", (c["id"],)).fetchone()["m"]
    return note(db, nid)


def note(db: Database, note_id) -> dict | None:
    r = db.one("SELECT * FROM crm_notes WHERE id=? AND deleted_at IS NULL", (note_id,))
    return {**dict(r), "pinned": bool(r["pinned"])} if r else None


def notes(db: Database, contact_id: str, limit: int = 200, before: int = 1 << 40) -> list[dict]:
    return [{**dict(r), "pinned": bool(r["pinned"])} for r in db.query(
        "SELECT * FROM crm_notes WHERE contact_id=? AND deleted_at IS NULL AND created_at<? ORDER BY created_at DESC, id DESC "
        "LIMIT ?", (contact_id, before, limit))]


def edit_note(db: Database, note_id, body) -> None:
    body = C._clean_text(body, "note", NOTE_MAX, multiline=True)
    if not body:
        raise C.ContactError("the note is empty")
    db.execute("UPDATE crm_notes SET body=?, updated_at=? WHERE id=? AND deleted_at IS NULL", (body, int(time.time()), note_id))


def pin_note(db: Database, n: dict, on: bool) -> None:
    """One pinned note per person: pinning another takes its place."""
    with db.transaction() as t:
        t.execute("UPDATE crm_notes SET pinned=? WHERE contact_id=?", (False, n["contact_id"]))
        if on:
            t.execute("UPDATE crm_notes SET pinned=? WHERE id=?", (True, n["id"]))


def delete_note(db: Database, note_id, on: bool = True) -> None:
    db.execute("UPDATE crm_notes SET deleted_at=?, pinned=? WHERE id=?", (int(time.time()) if on else None, False, note_id))


# --- follow-ups -----------------------------------------------------------------------------------------------

def parse_due(raw, cfg: Config) -> str:
    try:
        d = date.fromisoformat(str(raw or "").strip())
    except ValueError:
        try:
            d = date.fromisoformat(C.parse_us_date(str(raw or "")))
        except ValueError:                             # ContactError is one too
            raise C.ContactError("pick a date") from None
    if not today(cfg) - timedelta(days=366) <= d <= today(cfg) + timedelta(days=3660):
        raise C.ContactError("that date is too far away")
    return d.isoformat()


def _already_reminded(cfg: Config, due: str) -> int | None:
    """Set for today after the reminder went out: the owner just wrote it, so no text about it."""
    now = local_now(cfg)
    return int(time.time()) if due <= now.date().isoformat() and now.hour >= cfg.follow_up_reminder_hour else None


def add_follow_up(db: Database, cfg: Config, contact_id, what, due, actor: str) -> dict:
    c = _someone(db, contact_id)
    what = " ".join((C._clean_text(what, "what to do", WHAT_MAX) or "").split())
    if not what:
        raise C.ContactError("say what to do")
    due, now = parse_due(due, cfg), int(time.time())
    with db.transaction() as t:
        if t.execute("SELECT COUNT(*) n FROM crm_followups WHERE contact_id=? AND done_at IS NULL AND removed_at IS NULL",
                     (c["id"],)).fetchone()["n"] >= OPEN_PER_PERSON:
            raise C.ContactError("this person has too many open follow-ups")
        t.execute("INSERT INTO crm_followups(contact_id, what, due, created_at, created_by, reminded_at) VALUES (?,?,?,?,?,?)",
                  (c["id"], what, due, now, actor, _already_reminded(cfg, due)))
        fid = t.execute("SELECT MAX(id) m FROM crm_followups WHERE contact_id=?", (c["id"],)).fetchone()["m"]
    return follow_up(db, fid)


def follow_up(db: Database, fid) -> dict | None:
    r = db.one("SELECT f.*, c.name FROM crm_followups f JOIN contacts c ON c.id=f.contact_id WHERE f.id=? AND "
               "f.removed_at IS NULL", (fid,))
    return dict(r) if r else None


def follow_ups(db: Database, contact_id: str | None = None, until: str | None = None, limit: int = 200) -> list[dict]:
    """Open ones, soonest first."""
    sql, params = "", []
    if contact_id:
        sql, params = sql + " AND f.contact_id=?", params + [contact_id]
    if until:
        sql, params = sql + " AND f.due<=?", params + [until]
    return [dict(r) for r in db.query(
        "SELECT f.*, c.name FROM crm_followups f JOIN contacts c ON c.id=f.contact_id WHERE f.done_at IS NULL AND "
        f"f.removed_at IS NULL AND c.archived_at IS NULL{sql} ORDER BY f.due, f.id LIMIT ?", (*params, limit))]


def finish(db: Database, fid, actor: str, done: bool = True) -> None:
    db.execute("UPDATE crm_followups SET done_at=?, done_by=? WHERE id=? AND removed_at IS NULL",
               (int(time.time()) if done else None, actor if done else None, fid))


def change_follow_up(db: Database, cfg: Config, fid, *, what=None, due=None) -> None:
    f = follow_up(db, fid)
    if not f:
        raise C.ContactError("no such follow-up")
    what = f["what"] if what is None else " ".join((C._clean_text(what, "what to do", WHAT_MAX) or "").split())
    if not what:
        raise C.ContactError("say what to do")
    new = f["due"] if due is None else parse_due(due, cfg)
    db.execute("UPDATE crm_followups SET what=?, due=?, reminded_at=? WHERE id=?",
               (what, new, f["reminded_at"] if new == f["due"] else _already_reminded(cfg, new), fid))


def remove_follow_up(db: Database, fid) -> None:
    db.execute("UPDATE crm_followups SET removed_at=? WHERE id=?", (int(time.time()), fid))


def due_words(due: str, cfg: Config) -> str:
    d, t = date.fromisoformat(due), today(cfg)
    n = (d - t).days
    if n in (0, 1, -1):
        return {0: "Today", 1: "Tomorrow", -1: "Yesterday"}[n]
    if 1 < n < 7:
        return d.strftime("%A")
    return d.strftime("%a, %b %-d" if d.year == t.year else "%b %-d, %Y")


def remind(db: Database, cfg: Config) -> int:
    """One text or email in the morning with everything that is due and wasn't told before."""
    if not (cfg.crm_enabled and cfg.follow_up_reminders) or local_now(cfg).hour < cfg.follow_up_reminder_hour:
        return 0
    rows = [f for f in follow_ups(db, until=today(cfg).isoformat()) if not f["reminded_at"]]
    if not rows:
        return 0
    from .auto_contacts import _channels
    from .gatekeeper import _owner_phone, queue_sms
    from .mailer import queue as queue_email
    text, email = _channels(db, cfg)
    if not (text or email):
        return 0                                       # tried again next minute; the Today screen shows them anyway
    line = lambda f: f"{f['what']} ({f['name']})"
    now, key = int(time.time()), f"followups:{today(cfg)}:{rows[0]['id']}:{len(rows)}"
    link = cfg.public_base_url.rstrip("/") + "/crm/"
    shown = "; ".join(line(f) for f in rows[:4]) + (f"; and {len(rows) - 4} more" if len(rows) > 4 else "")
    own, phone = _owner_phone(db)
    with db.transaction() as t:
        for f in rows:
            t.execute("UPDATE crm_followups SET reminded_at=? WHERE id=?", (now, f["id"]))
        if text:
            queue_sms(t, cfg=cfg, dedup_key=key, kind="admin_notice", to=phone, contact_id=own["id"],
                      body=f"{cfg.app_name}: to do today: {shown}.")
    if email:
        queue_email(db, dedup_key=key, kind="followups", to_addr=cfg.approval_to,
                    subject=f"To do today: {len(rows)} follow-up{'s' if len(rows) != 1 else ''}",
                    body="\n".join(f"- {line(f)}, {due_words(f['due'], cfg).lower()}" for f in rows)
                         + f"\n\nOpen the CRM:\n{link}\n")
    log.info("follow-up reminder: %d due", len(rows))
    return len(rows)


def coming_dates(db: Database, cfg: Config, days: int = 7) -> list[dict]:
    """Birthdays and anniversaries in the next days."""
    t, out = today(cfg), []
    for r in db.query("SELECT id, name, dates_json FROM contacts WHERE archived_at IS NULL AND is_owner=? AND "
                      "status<>'drop' AND dates_json<>'[]'", (False,)):
        for d in json.loads(r["dates_json"]):
            m = C.DATE_RE.match(d.get("date") or "")
            if not m or d.get("label") not in ("birthday", "anniversary", "spouse birthday"):
                continue
            for y in (t.year, t.year + 1):
                try:
                    when = date(y, int(m[2]), int(m[3]))
                except ValueError:
                    when = date(y, 2, 28)              # born on February 29
                if 0 <= (when - t).days <= days:
                    out.append({"id": r["id"], "name": r["name"], "label": d["label"], "due": when.isoformat()})
    return sorted(out, key=lambda x: x["due"])


# --- activity ---------------------------------------------------------------------------------------------------

def _number(cfg, raw) -> str | None:
    try:
        return C.normalize_phone(raw or "", cfg.default_country_code)
    except C.ContactError:
        return None


def keep_call(db: Database, src: dict) -> None:
    """Save a finished call for the CRM. Never gets in the way of handling the call itself."""
    from .agentline import _first, _transcript as turns_of
    try:
        call, out = src.get("call_id") or src.get("id"), str(src.get("direction") or "").lower() == "outbound"
        if not call or src.get("test") is True or db.one("SELECT 1 FROM crm_calls WHERE call_id=?", (str(call)[:80],)):
            return
        number = _first(src, "to_number", "to") if out else _first(src, "from_number", "from", "caller")
        secs, summary = src.get("duration_seconds"), src.get("summary")
        db.execute("INSERT INTO crm_calls(call_id, direction, number, at, seconds, summary, transcript_json) VALUES (?,?,?,?,?,?,?)",
                   (str(call)[:80], "outbound" if out else "inbound", str(number)[:40] if number else None, int(time.time()),
                    int(secs) if isinstance(secs, (int, float)) else None, summary if isinstance(summary, str) else None,
                    json.dumps(turns_of(src.get("transcript"), 5000, 1_000_000), ensure_ascii=False)))
    except Exception as e:                             # a retry that came at the same moment, or something odd in the data
        log.warning("call not saved for the CRM (%s)", type(e).__name__)


def sync(db: Database, cfg: Config, since: int = 0) -> int:
    """Copy what happened since then into crm_activity. Safe to run again over the same time."""
    have = {r["akey"]: dict(r) for r in db.query("SELECT akey, ref, outcome, seconds FROM crm_activity WHERE at>?",
                                                 (since - 40 * 86400 if since else 0,))}
    owners: dict[str, str | None] = {}
    new = 0

    def who(number):
        if number not in owners:
            ids = C.find_by_phone(db, number, cfg.default_country_code) if number else []
            owners[number] = ids[0]["id"] if ids else None
        return owners[number]

    def put(key, kind, at, *, number=None, contact_id=None, outcome=None, seconds=None, ref=None, title=None):
        nonlocal new
        was = have.get(key)
        if was is None:
            contact_id = contact_id or who(number)
            if not contact_id and not number:
                return
            db.execute("INSERT INTO crm_activity(akey, contact_id, number, kind, at, outcome, seconds, ref, title) VALUES "
                       "(?,?,?,?,?,?,?,?,?)", (key, contact_id, number, kind, at, outcome, seconds, ref, title))
            new += 1
        elif (outcome and was["outcome"] != outcome) or (ref and was["ref"] != ref) or (seconds is not None and was["seconds"] != seconds):
            db.execute("UPDATE crm_activity SET outcome=COALESCE(?, outcome), ref=COALESCE(?, ref), "
                       "seconds=COALESCE(?, seconds) WHERE akey=?", (outcome, ref, seconds, key))
        have[key] = {"outcome": outcome or (was or {}).get("outcome"), "ref": ref or (was or {}).get("ref"),
                     "seconds": seconds if seconds is not None else (was or {}).get("seconds")}

    for r in db.query("SELECT id, contact_id, to_number, status, result, created_at FROM outgoing_calls WHERE updated_at>? AND "
                      "kind='person' AND tries>0 ORDER BY id", (since,)):
        outcome = r["result"] if r["result"] else ("failed" if r["status"] == "failed" else None)
        put(f"oc:{r['id']}", "call_out", r["created_at"], number=r["to_number"], contact_id=r["contact_id"], outcome=outcome)
    for r in db.query("SELECT event_id, name, data_json, received_at FROM events WHERE received_at>? AND (name='sms.received' OR "
                      "name IN ('call.received','call.completed')) ORDER BY received_at", (since,)):
        try:
            d = json.loads(r["data_json"])
        except ValueError:
            continue
        if d.get("synthetic"):
            continue
        if r["name"] == "sms.received":
            put(f"ev:{r['event_id']}", "text_in", r["received_at"], number=_number(cfg, d.get("from")), ref=r["event_id"])
            continue
        call, done = d.get("callId"), r["name"] == "call.completed"
        if not call:
            continue
        secs = d.get("durationSeconds")
        secs = int(secs) if done and isinstance(secs, (int, float)) else None
        if (d.get("direction") or "inbound").lower() == "inbound":
            put(f"call:{call}"[:191], "call_in", r["received_at"], number=_number(cfg, d.get("from")), seconds=secs,
                ref=r["event_id"] if done else None)
        elif done:
            t = db.one("SELECT outgoing_call_id FROM outgoing_call_tries WHERE call_id=?", (call,))
            if t and f"oc:{t['outgoing_call_id']}" in have:
                put(f"oc:{t['outgoing_call_id']}", "call_out", 0, seconds=secs, ref=r["event_id"])
    for r in db.query("SELECT call_id, number, at, seconds FROM crm_calls WHERE at>? AND direction='inbound'", (since,)):
        put(f"call:{r['call_id']}"[:191], "call_in", r["at"], number=_number(cfg, r["number"]), seconds=r["seconds"])
    for r in db.query("SELECT id, contact_id, to_number, sent_at FROM sms_outbox WHERE kind='dante' AND status='sent' AND "
                      "sent_at>? AND (part IS NULL OR part=1)", (since,)):
        put(f"sms:{r['id']}", "text_out", r["sent_at"], number=r["to_number"], contact_id=r["contact_id"])
    for r in db.query("SELECT id, at, detail FROM audit_log WHERE action='scheduling.booked' AND at>?", (since,)):
        try:
            d = json.loads(r["detail"] or "{}")
            start = int(datetime.fromisoformat(d["start"]).timestamp())
        except (ValueError, KeyError, TypeError):
            continue
        put(f"appt:{r['id']}", "booking", r["at"], contact_id=d.get("contact_id"), title=str(d.get("title") or "")[:120],
            seconds=start)                             # for an appointment: when it starts
    return new


KINDS = {"call_in": "call", "call_out": "call", "text_in": "text", "text_out": "text", "booking": "date"}


def _record(db: Database, key: str) -> dict | None:
    """The whole call behind an activity line (its akey), as crm_calls has it."""
    if key.startswith("call:"):
        r = db.one("SELECT * FROM crm_calls WHERE call_id=?", (key[5:],))
    else:
        r = db.one("SELECT k.* FROM crm_calls k JOIN outgoing_call_tries t ON t.call_id=k.call_id WHERE t.outgoing_call_id=? "
                   "ORDER BY t.try_no DESC", (int(key[3:]),))
    return {"summary": r["summary"], "transcript": json.loads(r["transcript_json"])} if r else None


def _transcript(db: Database, cfg: Config, name: str, event_id, record: dict | None) -> tuple[str | None, list[dict]]:
    r = db.one("SELECT data_json FROM events WHERE event_id=?", (event_id,)) if event_id and not record else None
    d = record or (json.loads(r["data_json"]) if r else {})
    turns = [{"who": cfg.voice_name if t.get("role") in ("agent", "assistant") else name, "text": t.get("text") or ""}
             for t in d.get("transcript") or [] if isinstance(t, dict)]
    return d.get("summary") if isinstance(d.get("summary"), str) else None, turns


def activity(db: Database, cfg: Config, c: dict, limit: int = 30, words: bool = True, money: bool = True,
             assistant: bool = False, before: int | None = None) -> list[dict]:
    """Everything with this person, newest first: calls, texts, appointments, notes, finished follow-ups.
    words=False leaves out what was said (someone whose texts the assistant may not read); money=False leaves out what
    they owe and paid. assistant=True leaves out calls the assistant wasn't given (sent to the owner only, or held as
    suspicious). before: only what happened before that time."""
    before = before or 1 << 40
    numbers = [p["value"] for p in c["phones"]]
    either = f" OR (contact_id IS NULL AND number IN ({','.join('?' * len(numbers))}))" if numbers else ""
    out = []
    for r in db.query(f"SELECT * FROM crm_activity WHERE (contact_id=?{either}) AND at<? ORDER BY at DESC, id DESC LIMIT ?",
                      (c["id"], *numbers, before, limit)):
        record = _record(db, r["akey"]) if r["kind"] in ("call_in", "call_out") else None
        if assistant and record and not r["ref"]:
            continue
        a = {"type": KINDS[r["kind"]], "kind": r["kind"], "at": r["at"], "outcome": r["outcome"], "text": None, "turns": [],
             "seconds": r["seconds"], "title": r["title"]}
        if words:
            if r["kind"] == "text_in":
                e = db.one("SELECT data_json FROM events WHERE event_id=?", (r["ref"],))
                a["text"] = json.loads(e["data_json"]).get("body") if e else None
            elif r["kind"] == "text_out":
                sms = db.one("SELECT body, group_key FROM sms_outbox WHERE id=?", (int(r["akey"][4:]),))
                if sms and sms["group_key"]:
                    a["text"] = " ".join(x["body"] for x in db.query("SELECT body FROM sms_outbox WHERE group_key=? "
                                                                     "ORDER BY part", (sms["group_key"],)))
                elif sms:
                    a["text"] = sms["body"]
            elif r["kind"] in ("call_in", "call_out"):
                if r["kind"] == "call_out":
                    oc = db.one("SELECT purpose FROM outgoing_calls WHERE id=?", (int(r["akey"][3:]),))
                    a["title"] = oc["purpose"] if oc else None
                a["text"], a["turns"] = _transcript(db, cfg, C.call_name(c) or "Them", r["ref"], record)
        out.append(a)
    out += [{"type": "note", "kind": "note", "at": n["created_at"], "text": n["body"], "id": n["id"], "by": n["created_by"],
             "pinned": n["pinned"]} for n in notes(db, c["id"], limit, before)]
    out += [{"type": "done", "kind": "done", "at": f["done_at"], "text": f["what"], "id": f["id"], "by": f["done_by"]}
            for f in db.query("SELECT * FROM crm_followups WHERE contact_id=? AND done_at IS NOT NULL AND removed_at IS "
                              "NULL AND done_at<? ORDER BY done_at DESC LIMIT ?", (c["id"], before, limit))]
    out += [{"type": "job", "kind": "job", "at": r["at"], "text": None, "title": r["name"], "id": r["job_id"], "by": r["by_whom"],
             "status": r["status"]}
            for r in db.query("SELECT h.*, j.name FROM crm_job_changes h JOIN crm_jobs j ON j.id=h.job_id WHERE j.contact_id=? AND "
                              "j.removed_at IS NULL AND h.at<? ORDER BY h.at DESC, h.id DESC LIMIT ?", (c["id"], before, limit))]
    from . import files
    out += files.activity(db, c["id"], before, limit)
    if money:
        out += [{"type": "money", "kind": m["kind"], "at": m["created_at"], "text": None, "title": m["what"], "id": m["id"],
                 "by": m["created_by"], "cents": m["cents"], "day": m["day"]}
                for m in db.query("SELECT * FROM crm_money WHERE contact_id=? AND voided_at IS NULL AND created_at<? ORDER BY created_at DESC LIMIT ?",
                                  (c["id"], before, limit))]
    return sorted(out, key=lambda a: -a["at"])[:limit]


def activity_page(db: Database, cfg: Config, c: dict, before: int | None = None, size: int = 100) -> tuple[list[dict], int | None]:
    """(one page, where the next one starts or None). Things of the same second are never split over two pages."""
    items = activity(db, cfg, c, size + 1, before=before)
    if len(items) <= size:
        return items, None
    cut = items[size]["at"]
    page = [a for a in items if a["at"] > cut]
    if not page:                                       # more than a page in one second
        return activity(db, cfg, c, 5000, before=before), None
    return page, cut + 1


# --- merging ------------------------------------------------------------------------------------------------------

class MergeError(C.ContactError):
    pass


def possible_duplicates(db: Database, contact_id: str | None = None, limit: int = 20) -> list[tuple[dict, dict]]:
    """Pairs that look like one person: the same name or the same email, unless the owner said they aren't."""
    seen, pairs = {}, []
    no = {(r["a"], r["b"]) for r in db.query("SELECT a, b FROM crm_not_same")}

    def pair(x, y):
        k = tuple(sorted((x, y)))
        if x != y and k not in no and k not in pairs and (not contact_id or contact_id in k):
            pairs.append(k)
    for r in db.query("SELECT id, name FROM contacts WHERE archived_at IS NULL ORDER BY created_at, id"):
        name = " ".join((r["name"] or "").lower().replace(".", "").split())
        if not name or tidy.looks_like_number(r["name"]):
            continue
        for other in seen.setdefault(name, []):
            pair(other, r["id"])
        seen[name].append(r["id"])
    mail: dict[str, list] = {}
    for r in db.query("SELECT p.contact_id, p.value FROM contact_points p JOIN contacts c ON c.id=p.contact_id WHERE "
                      "p.kind='email' AND c.archived_at IS NULL ORDER BY c.created_at, c.id"):
        for other in mail.setdefault(r["value"], []):
            pair(other, r["contact_id"])
        mail[r["value"]].append(r["contact_id"])
    return [(C.get(db, a), C.get(db, b)) for a, b in pairs[:limit]]


def not_same(db: Database, a: str, b: str) -> None:
    a, b = sorted((a, b))
    if a != b and not db.one("SELECT 1 FROM crm_not_same WHERE a=? AND b=?", (a, b)):
        db.execute("INSERT INTO crm_not_same(a, b) VALUES (?,?)", (a, b))


FILL = ("title", "suffix", "nickname", "say_as", "organisation", "relationship", "kind", "stage", "source", "source_note", "website")
LONG = ("user_notes", "agent_notes", "instructions", "voice_notes")
LISTS = (("phones", C.MAX_POINTS, "phone numbers"), ("emails", C.MAX_POINTS, "emails"),
         ("addresses", C.MAX_ADDRESSES, "addresses"), ("dates", C.MAX_DATES, "dates"), ("tags", C.MAX_TAGS, "labels"))
CAREFUL = ("opt_out", "drop", "reject")                # whichever entry says so wins, in this order
TRUST_UP = ("low", "unknown", "normal", "high")


def merged_fields(keep: dict, other: dict) -> tuple[dict, list[str]]:
    """(changes to `keep`, longer texts that didn't fit and become notes)."""
    out, spill = {}, []
    if keep["is_owner"] != other["is_owner"] and other["is_owner"]:
        raise MergeError("That one is you. Open your own page and merge from there.")
    if tidy.looks_like_number(keep["name"]) and not tidy.looks_like_number(other["name"]):
        out.update({k: other[k] for k in ("name", "first_name", "last_name", "is_company")})
    for f in FILL:
        if not keep[f] and other[f]:
            out[f] = other[f]
    if not keep["call_style"] and other["call_style"]:
        out["call_style"] = other["call_style"]
    if any(k not in keep["own"] for k in other["own"]):
        out["own"] = {**other["own"], **keep["own"]}
    for f in LONG:
        a, b = keep[f], other[f]
        if b and b != a:
            both = f"{a}\n\n{b}" if a else b
            if len(both) <= C.TEXT_LIMITS[f]:
                out[f] = both
            else:
                spill.append(b)
    for f, most, words in LISTS:
        key = (lambda x: x["value"]) if f in ("phones", "emails") else \
            (lambda x: x.lower()) if f == "tags" else (lambda x: json.dumps({k: v for k, v in x.items() if k != "label"}, sort_keys=True))
        have = {key(x) for x in keep[f]}
        more = [x for x in other[f] if key(x) not in have]
        if len(keep[f]) + len(more) > most:
            raise MergeError(f"Together they have more than {most} {words}. Remove some first, then merge.")
        if more:
            out[f] = keep[f] + more
    if not keep["is_owner"]:
        for s in CAREFUL:
            if s in (keep["status"], other["status"]):
                out["status"] = s
                break
        if other["status"] != "pending":               # a pending entry has no permissions the owner chose
            for f in ("may_text", "may_call", "may_share_private"):
                if keep["status"] == "pending":
                    out[f] = other[f]
                elif keep[f] and not other[f]:
                    out[f] = False
            out["trust_level"] = other["trust_level"] if keep["status"] == "pending" else \
                min(keep["trust_level"], other["trust_level"], key=TRUST_UP.index)
    return {k: v for k, v in out.items() if v != keep.get(k)}, spill


MOVE = ("crm_files", "crm_jobs", "crm_money", "crm_notes", "crm_followups", "crm_activity", "outgoing_calls", "held_messages", "sms_outbox")


def merge(db: Database, cfg: Config, keep_id: str, other_id: str, actor: str) -> dict:
    """One person from two entries. `other` is archived and points to `keep`; the more careful permission wins."""
    from . import gatekeeper
    keep, other = _someone(db, keep_id), _someone(db, other_id)
    if keep["id"] == other["id"]:
        raise MergeError("Choose another person.")
    merged_fields(keep, other)                         # refuses here if it can't be done, before anything changes
    waiting, blocked = [x for x in (keep, other) if x["status"] == "pending"], \
        [x["status"] for x in (keep, other) if x["status"] in CAREFUL]
    if len(waiting) == 1:                              # the owner says who they are: that settles the open question
        status = sorted(blocked, key=CAREFUL.index)[0] if blocked else "active"
        gatekeeper.set_status(db, cfg, waiting[0]["id"], status, actor)
    fields, spill = merged_fields(keep, other)
    if keep["status"] == "pending" and other["status"] == "active":
        fields["status"] = "active"
    C.set_archived(db, other["id"], True, actor)
    try:
        C.update(db, keep["id"], fields, actor, country_code=cfg.default_country_code, action="merge")
    except Exception:
        C.set_archived(db, other["id"], False, actor)
        raise
    now, pinned = int(time.time()), any(n["pinned"] for n in notes(db, keep["id"], NOTES_PER_PERSON))
    with db.transaction() as t:
        t.execute("UPDATE contacts SET merged_into=? WHERE id=?", (keep["id"], other["id"]))
        t.execute("UPDATE contacts SET merged_into=? WHERE merged_into=?", (keep["id"], other["id"]))
        if pinned:
            t.execute("UPDATE crm_notes SET pinned=? WHERE contact_id=?", (False, other["id"]))
        for table in MOVE:
            t.execute(f"UPDATE {table} SET contact_id=? WHERE contact_id=?", (keep["id"], other["id"]))
        for body in spill:
            t.execute("INSERT INTO crm_notes(contact_id, body, pinned, created_at, created_by, updated_at) VALUES "
                      "(?,?,?,?,?,?)", (keep["id"], body[:NOTE_MAX], False, now, actor, now))
        last = t.execute("SELECT MAX(last_conversation_at) m FROM contacts WHERE id IN (?,?)", (keep["id"], other["id"])).fetchone()["m"]
        t.execute("UPDATE contacts SET last_conversation_at=? WHERE id=?", (last, keep["id"]))
    log.info("contacts merged %s <- %s", keep["id"], other["id"])
    return C.get(db, keep["id"])


# --- the worker ------------------------------------------------------------------------------------------------------

class ClientJobs:
    def __init__(self, cfg: Config, db: Database):
        self.cfg, self.db = cfg, db
        self._synced = self._reminded = self._cleaned = 0.0

    def run_once(self) -> None:
        now = time.time()
        if now - self._synced >= SYNC_EVERY_S:
            sync(self.db, self.cfg, int(now - OVERLAP_S) if self._synced else 0)   # everything once, after a start
            self._synced = now
        if now - self._cleaned >= 3600:
            self._cleaned = now
            from . import files
            files.clean_up(self.db, self.cfg)
        if now - self._reminded >= REMIND_EVERY_S:
            self._reminded = now
            remind(self.db, self.cfg)
