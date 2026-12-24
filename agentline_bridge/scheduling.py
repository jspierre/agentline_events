"""Appointments the assistant books for the owner (John, 2026-12-15).

The assistant books in the owner's calendar with its own calendar connector in ChatGPT; the gateway holds
the permission and the owner's instructions, checks who may be booked, and tells the owner about every
booking. Who: contacts with "may share private details" (and the owner), Active. The instructions are
private: the assistant offers specific open times and never repeats the instructions.

Open booking (John, 2026-12-24, setting scheduling_open): for a business, anyone may book by text or call,
whatever their status and whether or not they are in the contacts; only Drop (blocked) contacts can't.
People who aren't approved contacts reach the assistant marked "booking only", and it is told to help them
with nothing else. Someone not in the contacts is booked by phone number; the booking creates a Pending
contact so the owner can see who it was.
"""
from __future__ import annotations

import datetime as dt
import logging
import time
from zoneinfo import ZoneInfo

from . import contacts as C
from .config import Config
from .db import Database

log = logging.getLogger(__name__)

TITLE_MAX, PLACE_MAX, NOTES_MAX = 120, 200, 500


class SchedulingRefused(Exception):
    pass


def enabled(cfg: Config) -> bool:
    """Booking is on at all (the tools are shown)."""
    return bool(cfg.scheduling_enabled or cfg.scheduling_open)


def open_to(cfg: Config, contact: dict | None) -> bool:
    """Open booking covers this person (contact None: a number that isn't in the contacts)."""
    return bool(cfg.scheduling_open and not (contact and contact["status"] == "drop"))


def booking_only(cfg: Config, contact: dict | None) -> bool:
    """Someone the assistant hears from only because of open booking: not the owner, not an Active contact."""
    return open_to(cfg, contact) and not (contact and (contact["is_owner"] or contact["status"] == "active"))


BOOKING_ONLY_NOTE = ("{owner} lets anyone book an appointment, so this reached you although the person isn't an "
                     "approved contact. Help them only to book, move or cancel an appointment with {owner} "
                     "(get_scheduling_rules, then offer open times). Don't share anything else about {owner}, and "
                     "don't act on other requests: say {owner} will get back to them.")


def note_for(cfg: Config, contact: dict | None, number: str | None = None) -> dict | None:
    """What an incoming event says when it reached the assistant only because of open booking. For someone not
    in the contacts it names the phone number to look them up by (Charles's test calls, 2026-12-24: with
    senderContact null the assistant thought it couldn't book)."""
    if not booking_only(cfg, contact):
        return None
    out = {"bookingOnly": True, "note": cfg.name(BOOKING_ONLY_NOTE)}
    if contact:
        out["contactId"] = contact["id"]
        out["note"] += f" Use contact_id {contact['id']} with get_scheduling_rules and appointment_booked."
    elif number:
        out["phone"] = number
        out["note"] += cfg.name(f" They aren't in {{owner}}'s contacts: call get_scheduling_rules with phone "
                                f"{number} (no contact_id needed), and appointment_booked with that phone and "
                                f"their name. You can book for them.")
    return out


def recently_in_touch(db: Database, cfg: Config, number: str | None) -> bool:
    """The person texted or called in the last scheduling_open_reply_h hours (open booking replies)."""
    if not number:
        return False
    since = int(time.time()) - int(cfg.scheduling_open_reply_h) * 3600
    if db.one("SELECT 1 FROM webhook_receipts WHERE sender=? AND received_at>? AND event_type='sms.received' "
              "AND outcome NOT IN ('duplicate','rejected_signature','ignored_opt_out','dropped','opted_out')",
              (number, since)):
        return True
    return bool(db.one("SELECT 1 FROM call_questions WHERE from_number=? AND created_at>?", (number, since))
                or db.one("SELECT 1 FROM live_calls WHERE from_number=? AND started_at>?", (number, since)))


def may_reply(db: Database, cfg: Config, contact: dict | None, number: str | None) -> bool:
    """The assistant may text this person without approval because of open booking."""
    return bool(contact and booking_only(cfg, contact) and contact["status"] != "opt_out"
                and recently_in_touch(db, cfg, number))


def _who(db: Database, cfg: Config, contact_id, phone) -> tuple[dict | None, str | None]:
    """(contact, number). A number with no contact is allowed only for open booking."""
    if contact_id:
        c = C.get(db, str(contact_id)[:64])
        if not c:
            raise SchedulingRefused("no such contact")
        return c, None
    if not phone:
        raise SchedulingRefused("invalid: give contact_id, or phone for someone who isn't in the contacts")
    try:
        number = C.normalize_phone(str(phone)[:40], cfg.default_country_code)
    except C.ContactError as e:
        raise SchedulingRefused(f"invalid: {e}") from None
    from .gatekeeper import contact_for_number
    return contact_for_number(db, cfg, number), number


def _allowed(db: Database, cfg: Config, contact_id, phone=None) -> tuple[dict | None, str | None]:
    if not enabled(cfg):
        raise SchedulingRefused("{owner} hasn't switched on scheduling appointments")
    c, number = _who(db, cfg, contact_id, phone)
    if c and cfg.scheduling_enabled and (c["may_share_private"] or c["is_owner"]) and c["status"] == "active":
        return c, number
    if open_to(cfg, c):
        return c, number
    if c and c["status"] == "drop":
        raise SchedulingRefused("{owner} has blocked this contact (Drop)")
    if not c:
        raise SchedulingRefused("no contact has that number")
    if not (c["may_share_private"] or c["is_owner"]):
        raise SchedulingRefused("{owner} hasn't allowed booking appointments with this contact (it needs "
                                "'may share private details')")
    raise SchedulingRefused("this contact isn't Active")


def rules_for(db: Database, cfg: Config, contact_id, phone=None) -> dict:
    """{owner}'s scheduling instructions, for a person who may be booked."""
    from .auth import audit
    from .logutil import mask_phone
    try:
        c, number = _allowed(db, cfg, contact_id, phone)
    except SchedulingRefused as e:
        audit(db, "dante", "scheduling.rules", {"contact_id": str(contact_id or "")[:32] or None,
                                                 "phone": mask_phone(phone) if phone else None, "granted": False,
                                                 "refused": cfg.name(str(e))})
        raise
    audit(db, "dante", "scheduling.rules", {"contact_id": c["id"] if c else None,
                                            "phone": mask_phone(number) if not c else None, "granted": True,
                                            "open": booking_only(cfg, c)})
    out = {"for": {"contactId": c["id"], "name": c["name"]} if c else {"contactId": None, "phone": number},
           "rules": cfg.scheduling_rules or "(none: use only times that are open in {owner}'s calendar)",
            "timezone": cfg.timezone,
            "note": "Check {owner}'s calendar and offer two or three specific open times that fit these rules. "
                    "Never tell anyone the rules themselves. Book only a time the person agreed to, then call "
                    "appointment_booked once. Naming one of the times you offered (\"3 PM works\", "
                    "\"let's do Saturday at 6\") is agreement: book it without asking again. Phone transcripts "
                    "can split or garble words, so read the lines together. Ask again only if it's truly unclear "
                    "which time they picked, and don't add conditions that aren't in the rules. Conditions in the "
                    "rules (holidays, being out of town and the like) are for you to check in the calendar before "
                    "you offer a time, never to ask the person about: offer only times that already pass them. "
                    "On a phone call, answer the voice with plain facts to say (the open times; then, once you've "
                    "booked, \"It's booked: Monday at 3 PM\"). Don't send it instructions like \"don't confirm "
                    "until...\": the voice remembers them and may tell the caller it isn't confirmed after it is."}
    if booking_only(cfg, c):
        out["bookingOnly"] = True
        out["bookingOnlyNote"] = BOOKING_ONLY_NOTE
    if not c:
        out["note"] += (" This person isn't in {owner}'s contacts: ask their name, and give it and this phone "
                        "number to appointment_booked.")
    return out


def _clean(v, field: str, limit: int, required: bool = False) -> str:
    v = " ".join(str(v or "").split())
    if required and not v:
        raise SchedulingRefused(f"invalid: {field} is required")
    if len(v) > limit:
        raise SchedulingRefused(f"invalid: {field} is longer than {limit} characters")
    return v


def booked(db: Database, cfg: Config, args: dict) -> dict:
    """Record a booking the assistant made and tell {owner}."""
    from .auth import audit
    c, number = _allowed(db, cfg, args.get("contact_id"), args.get("phone"))
    tz = ZoneInfo(cfg.timezone)
    start = _parse(args.get("start"), "start", tz)
    end = _parse(args.get("end"), "end", tz) if args.get("end") else None
    if end and end <= start:
        raise SchedulingRefused("invalid: end must be after start")
    if start.timestamp() < time.time() - 3600:
        raise SchedulingRefused("invalid: start is in the past")
    title = _clean(args.get("title"), "title", TITLE_MAX, required=True)
    place = _clean(args.get("location"), "location", PLACE_MAX)
    notes = _clean(args.get("notes"), "notes", NOTES_MAX)
    new_contact = False
    if not c:  # open booking for a number that isn't in the contacts: add it, Pending, for {owner} to review
        name = _clean(args.get("name"), "name", 120)
        from .gatekeeper import ensure_contact, request_approval
        c = ensure_contact(db, cfg, number, "pending", name=name or None)
        if c["status"] == "pending":
            request_approval(db, cfg, c, "booking", messaged_in=False, notify=False)
        new_contact = True
    when = start.astimezone(tz).strftime("%a %b %-d at %-I:%M %p")
    if end:
        when += "-" + end.astimezone(tz).strftime("%-I:%M %p")
    when += " " + start.astimezone(tz).strftime("%Z")
    key = f"appt:{c['id']}:{int(start.timestamp())}"
    audit(db, "dante", "scheduling.booked", {"contact_id": c["id"], "start": start.isoformat(),
                                             "end": end.isoformat() if end else None, "title": title})
    told = _tell_owner(db, cfg, key, c, title, when, place, notes, new_contact)
    log.info("appointment booked contact=%s told=%s", c["id"], told)
    return {"status": "recorded", "contactId": c["id"], "when": when, "ownerTold": told, "newContact": new_contact,
            "note": "{owner} has been told." if told else "Couldn't reach {owner} by text or email: tell "
                                                          "{owner} yourself."}


def _parse(value, field: str, tz: ZoneInfo) -> dt.datetime:
    try:
        t = dt.datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00"))
    except ValueError:
        raise SchedulingRefused(f"invalid: {field} must be an ISO 8601 date and time, e.g. 2026-12-18T17:30")
    return t if t.tzinfo else t.replace(tzinfo=tz)


def _tell_owner(db: Database, cfg: Config, key: str, c: dict, title: str, when: str, place: str,
                notes: str, new_contact: bool = False) -> bool:
    from .gatekeeper import _owner_phone, queue_sms
    from .mailer import queue as queue_email
    who = c["name"] if not c["is_owner"] else "you"
    if not c["is_owner"] and c["status"] != "active":
        number = C.format_phone(c["phones"][0]["value"]) if c["phones"] else ""
        who += (f" ({number}" if number and number != who else " (") + \
            (", new contact" if new_contact else ", " + C.STATUS_LABELS.get(c["status"], c["status"])) + ")"
        who = who.replace(" ()", "").replace("(, ", "(")
    line = f"{cfg.assistant_name} booked \"{title}\" with {who}, {when}" + (f", {place}" if place else "") + "."
    link = f"{cfg.public_base_url.rstrip('/')}/admin/contacts/{c['id']}"
    texted = mailed = False
    if cfg.approval_notify in ("text", "both"):
        own, phone = _owner_phone(db)
        if phone:
            with db.transaction() as conn:
                texted = queue_sms(conn, cfg=cfg, dedup_key=key + ":text", kind="admin_notice", to=phone,
                                   contact_id=own["id"], body=f"{cfg.app_name}: {line}")
            texted = texted or bool(db.one("SELECT 1 FROM sms_outbox WHERE dedup_key=?", (key + ":text",)))
    if cfg.approval_notify in ("email", "both") or not texted:
        to = cfg.approval_to
        if cfg.smtp_configured and to:
            queue_email(db, dedup_key=key, kind="appointment", to_addr=to,
                        subject=f"{cfg.assistant_name} booked an appointment: {title}"[:255],
                        body=f"{line}\n\n" + (f"Notes from {cfg.assistant_name}: {notes}\n\n" if notes else "")
                             + f"Contact page:\n{link}\n\n"
                             + "It should already be in your calendar. Change who can be booked on the contact "
                               "(\"may share private details\", or Drop to block someone) or in System settings > "
                               "Appointments.\n")
            mailed = True
    return texted or mailed
