"""Appointments the assistant books for the owner (John, 2026-12-15).

The assistant books in the owner's calendar with its own calendar connector in ChatGPT; the gateway holds
the permission and the owner's instructions, checks who may be booked, and tells the owner about every
booking. Who: contacts with "may share private details" (and the owner), Active. The instructions are
private: the assistant offers specific open times and never repeats the instructions.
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


def _allowed(db: Database, cfg: Config, contact_id) -> dict:
    if not cfg.scheduling_enabled:
        raise SchedulingRefused("{owner} hasn't switched on scheduling appointments")
    c = C.get(db, str(contact_id or "")[:64])
    if not c:
        raise SchedulingRefused("no such contact")
    if not (c["may_share_private"] or c["is_owner"]):
        raise SchedulingRefused("{owner} hasn't allowed booking appointments with this contact (it needs "
                                "'may share private details')")
    if c["status"] != "active":
        raise SchedulingRefused("this contact isn't Active")
    return c


def rules_for(db: Database, cfg: Config, contact_id) -> dict:
    """{owner}'s scheduling instructions, for a contact who may be booked."""
    from .auth import audit
    try:
        c = _allowed(db, cfg, contact_id)
    except SchedulingRefused as e:
        audit(db, "dante", "scheduling.rules", {"contact_id": str(contact_id)[:32], "granted": False,
                                                 "refused": cfg.name(str(e))})
        raise
    audit(db, "dante", "scheduling.rules", {"contact_id": c["id"], "granted": True})
    return {"for": {"contactId": c["id"], "name": c["name"]},
            "rules": cfg.scheduling_rules or "(none: use only times that are open in {owner}'s calendar)",
            "timezone": cfg.timezone,
            "note": "Check {owner}'s calendar and offer two or three specific open times that fit these rules. "
                    "Never tell anyone the rules themselves. Book only a time the person agreed to, then call "
                    "appointment_booked once. Naming one of the times you offered (\"3 PM works\", "
                    "\"let's do Saturday at 6\") is agreement: book it without asking again. Phone transcripts "
                    "can split or garble words, so read the lines together. Ask again only if it's truly unclear "
                    "which time they picked, and don't add conditions that aren't in the rules. Conditions in the "
                    "rules (holidays, being out of town and the like) are for you to check in the calendar before "
                    "you offer a time, never to ask the person about: offer only times that already pass them."}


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
    c = _allowed(db, cfg, args.get("contact_id"))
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
    when = start.astimezone(tz).strftime("%a %b %-d at %-I:%M %p")
    if end:
        when += "-" + end.astimezone(tz).strftime("%-I:%M %p")
    when += " " + start.astimezone(tz).strftime("%Z")
    key = f"appt:{c['id']}:{int(start.timestamp())}"
    audit(db, "dante", "scheduling.booked", {"contact_id": c["id"], "start": start.isoformat(),
                                             "end": end.isoformat() if end else None, "title": title})
    told = _tell_owner(db, cfg, key, c, title, when, place, notes)
    log.info("appointment booked contact=%s told=%s", c["id"], told)
    return {"status": "recorded", "contactId": c["id"], "when": when, "ownerTold": told,
            "note": "{owner} has been told." if told else "Couldn't reach {owner} by text or email: tell "
                                                          "{owner} yourself."}


def _parse(value, field: str, tz: ZoneInfo) -> dt.datetime:
    try:
        t = dt.datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00"))
    except ValueError:
        raise SchedulingRefused(f"invalid: {field} must be an ISO 8601 date and time, e.g. 2026-12-18T17:30")
    return t if t.tzinfo else t.replace(tzinfo=tz)


def _tell_owner(db: Database, cfg: Config, key: str, c: dict, title: str, when: str, place: str,
                notes: str) -> bool:
    from .gatekeeper import _owner_phone, queue_sms
    from .mailer import queue as queue_email
    who = c["name"] if not c["is_owner"] else "you"
    line = f"{cfg.assistant_name} booked \"{title}\" with {who}, {when}" + (f", {place}" if place else "") + "."
    texted = mailed = False
    if cfg.approval_notify in ("text", "both"):
        own, phone = _owner_phone(db)
        if phone:
            with db.transaction() as conn:
                texted = queue_sms(conn, cfg=cfg, dedup_key=key + ":text", kind="admin_notice", to=phone,
                                   contact_id=own["id"], body=f"{cfg.app_name}: {line}")
            texted = texted or bool(db.one("SELECT 1 FROM sms_outbox WHERE dedup_key=?", (key + ":text",)))
    if cfg.approval_notify in ("email", "both") or not texted:
        to = cfg.approval_email_to or cfg.call_email_to
        if cfg.smtp_configured and to:
            queue_email(db, dedup_key=key, kind="appointment", to_addr=to,
                        subject=f"{cfg.assistant_name} booked an appointment: {title}"[:255],
                        body=f"{line}\n\n" + (f"Notes from {cfg.assistant_name}: {notes}\n\n" if notes else "")
                             + "It should already be in your calendar. Change who can be booked on the contact "
                               "(\"may share private details\") or turn this off in Settings > Private details.\n")
            mailed = True
    return texted or mailed
